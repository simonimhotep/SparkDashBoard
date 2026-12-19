"""Tests for 5-step disconnect cleanup (queued race), release_unconfirmed controls, and 4-condition crash recovery."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spark_media_manager.orchestrator import Orchestrator, OrchestratorError
from spark_media_manager.store import StateStore

from .helpers import FakeLlmAdapter, FakeStudio, make_test_config


class RecoveryAndDisconnectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_test_config(Path(self.tmp.name))
        self.store = StateStore(self.cfg.state_db)
        self.studio = FakeStudio(Path(self.cfg.studio_home))
        self.mem_avail = 40000
        self.studio.available_mb = self.mem_avail
        self.adapter = FakeLlmAdapter(self.cfg.llm_deployments[0])
        self.adapter.on_stop = lambda: setattr(self.studio, "available_mb", 118000) or setattr(self, "mem_avail", 118000)
        self.adapter.on_restore = lambda: setattr(self.studio, "available_mb", 40000) or setattr(self, "mem_avail", 40000)
        self.orch = Orchestrator(
            self.cfg,
            self.store,
            self.studio,
            adapters={"atomicchat-fp8": self.adapter},
            meminfo_fn=lambda: {"MemAvailable": self.mem_avail, "MemFree": self.mem_avail},
        )
        self.orch.set_preempt_allowed("atomicchat-fp8", True, "test")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_preempted_disconnect_cancels_even_queued_unloaded_job(self) -> None:
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_video",
            model_id="fasth3",
            caller_params={"prompt": "queued race"},
        )
        # Model is NOT loaded yet, job is only 'queued' — MUST STILL cancel before restoring LLM (§3.2)!
        self.studio.modules["comfy"]["loaded"] = False
        self.assertEqual(self.studio.jobs[job["studio_job_id"]]["status"], "queued")

        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.wait_for_job(job["job_id"], is_disconnected=lambda: True)
        self.assertEqual(ctx.exception.code, "client_disconnected")
        self.assertIn(job["studio_job_id"], self.studio.cancel_calls)
        self.assertEqual(self.studio.jobs[job["studio_job_id"]]["status"], "cancelled")
        self.assertEqual(self.adapter.state, "running")

    def test_non_preempted_disconnect_keeps_background_studio_job(self) -> None:
        self.adapter.state = "stopped"
        self.mem_avail = 118000
        self.studio.available_mb = 118000
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "keep running"},
        )
        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.wait_for_job(job["job_id"], is_disconnected=lambda: True)
        self.assertEqual(ctx.exception.code, "client_disconnected")
        self.assertEqual(self.studio.cancel_calls, [])
        self.assertEqual(self.studio.jobs[job["studio_job_id"]]["status"], "queued")

    def test_release_unconfirmed_manual_recheck_and_force_restore_guards(self) -> None:
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_video",
            model_id="fasth3",
            caller_params={"prompt": "stuck release"},
        )
        self.studio.jobs[job["studio_job_id"]]["status"] = "done"
        self.studio.release_fails = True

        with self.assertRaises(OrchestratorError):
            self.orch.wait_for_job(job["job_id"])

        op_id = job["pause_operation_id"]
        self.assertEqual(self.store.get_operation(op_id)["state"], "release_unconfirmed")
        self.assertEqual(self.adapter.state, "stopped")

        # Safe manual recheck MUST refuse restore while module is still loaded.
        rechecked = self.orch.recheck_and_restore(op_id)
        self.assertEqual(rechecked["state"], "release_unconfirmed")
        self.assertEqual(self.adapter.restore_calls, 0)

        # Force restore MUST require both confirmed=True and ack_risk=True.
        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.force_restore(op_id, confirmed=True, ack_risk=False)
        self.assertEqual(ctx.exception.code, "confirmation_required")

        # Once Studio release works, periodic recheck automatically restores LLM!
        self.studio.release_fails = False
        self.orch.periodic_recheck_once()
        self.assertEqual(self.store.get_operation(op_id)["state"], "completed")
        self.assertEqual(self.adapter.state, "running")

    def test_crash_recovery_four_conditions_and_external_start(self) -> None:
        # Case A: Externally started during crash -> close record without stopping or double-starting
        op_ext = self.store.create_operation(
            "preempt",
            "atomicchat-fp8",
            state="paused",
            pause_before_state="running",
            owned_by_service=True,
            desired_restore_state="running",
            deployment_identity={"kind": "container", "container_id": self.adapter.container_id, "image_digest": self.adapter.image_digest},
        )
        self.adapter.state = "running"
        self.orch.reconcile_on_startup()
        self.assertEqual(self.store.get_operation(op_ext["operation_id"])["state"], "closed_external_start")
        self.assertEqual(self.adapter.stop_calls, 0)
        self.assertEqual(self.adapter.restore_calls, 0)

        # Case B: Identity mismatch -> unknown, refuse auto-restore
        self.adapter.state = "stopped"
        op_drift = self.store.create_operation(
            "preempt",
            "atomicchat-fp8",
            state="paused",
            pause_before_state="running",
            owned_by_service=True,
            desired_restore_state="running",
            deployment_identity={"kind": "container", "container_id": "wrong-id", "image_digest": self.adapter.image_digest},
        )
        self.orch.reconcile_on_startup()
        self.assertEqual(self.store.get_operation(op_drift["operation_id"])["state"], "unknown")
        self.assertEqual(self.adapter.restore_calls, 0)

        # Case C: Still stopped + matching identity + active Studio job -> cancels job, releases module, then restores!
        self.store.update_operation(op_drift["operation_id"], state="aborted", owned_by_service=False, finished=True)
        self.studio.jobs["orphan-1"] = {"id": "orphan-1", "kind": "video", "status": "queued", "outputs": []}
        self.studio.modules["comfy"]["loaded"] = True
        self.mem_avail = 118000
        self.studio.available_mb = 118000
        op_ok = self.store.create_operation(
            "preempt",
            "atomicchat-fp8",
            studio_job_id="orphan-1",
            state="paused",
            pause_before_state="running",
            owned_by_service=True,
            desired_restore_state="running",
            deployment_identity={"kind": "container", "container_id": self.adapter.container_id, "image_digest": self.adapter.image_digest},
        )
        self.orch.reconcile_on_startup()
        self.assertIn("orphan-1", self.studio.cancel_calls)
        self.assertFalse(self.studio.modules["comfy"]["loaded"])
        self.assertEqual(self.store.get_operation(op_ok["operation_id"])["state"], "completed")
        self.assertEqual(self.adapter.state, "running")


if __name__ == "__main__":
    unittest.main()
