"""Tests for caller binding precedence, preemption policy, quiet check, restore-before-return, and ThermalStop defense."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spark_media_manager.orchestrator import Orchestrator, OrchestratorError
from spark_media_manager.store import StateStore

from .helpers import FakeLlmAdapter, FakeStudio, make_test_config


class OrchestratorPreemptTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_preempt_denied_by_default(self) -> None:
        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.submit_job(
                principal="dsh",
                tool_name="studio_generate_video",
                model_id="fasth3",
                caller_params={"prompt": "ocean waves"},
            )
        self.assertEqual(ctx.exception.code, "preempt_disabled")
        self.assertEqual(self.adapter.stop_calls, 0)

    def test_preempt_refused_when_in_flight_nonzero_or_unknown(self) -> None:
        self.orch.set_preempt_allowed("atomicchat-fp8", True, "test")
        for val in (1, None):
            self.adapter.in_flight = val
            with self.assertRaises(OrchestratorError) as ctx:
                self.orch.submit_job(
                    principal="dsh",
                    tool_name="studio_generate_video",
                    model_id="fasth3",
                    caller_params={"prompt": f"busy-{val}"},
                )
            self.assertEqual(ctx.exception.code, "llm_not_idle")
            self.assertEqual(self.adapter.stop_calls, 0)

    def test_dynamic_external_model_does_not_fall_back_to_stale_static_binding(self) -> None:
        self.store.set_caller_binding("dsh", "atomicchat-fp8", "stale static binding")
        resolved = self.orch.resolve_caller_deployment("dsh", dynamic_model="some-cloud/model-x")
        self.assertEqual(resolved["status"], "confirmed_external")
        self.assertIsNone(resolved["deployment_id"])

    def test_unconfirmed_caller_triggers_flag_on_preempt(self) -> None:
        self.orch.set_preempt_allowed("atomicchat-fp8", True, "test")
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_video",
            model_id="fasth3",
            caller_params={"prompt": "test clip"},
        )
        self.assertEqual(job["preempted_deployment"], "atomicchat-fp8")
        self.assertTrue(job["caller_llm_unconfirmed"])
        self.assertEqual(self.adapter.stop_calls, 1)

        # Complete Studio job and verify wait actively releases comfy and restores LLM BEFORE returning.
        self.studio.jobs[job["studio_job_id"]]["status"] = "done"
        waited = self.orch.wait_for_job(job["job_id"], principal="dsh")
        self.assertEqual(waited["status"], "done")
        self.assertEqual(waited["restore_status"], "completed")
        self.assertEqual(self.adapter.state, "running")
        self.assertEqual(self.adapter.restore_calls, 1)
        self.assertFalse(self.studio.modules["comfy"]["loaded"])

    def test_restore_failure_persists_artifact_and_raises_clear_error(self) -> None:
        self.orch.set_preempt_allowed("atomicchat-fp8", True, "test")
        self.adapter.restore_fails = True
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_video",
            model_id="fasth3",
            caller_params={"prompt": "restore fail clip"},
        )
        art = Path(self.cfg.studio_home) / "renders" / "out.mp4"
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_bytes(b"mp4bytes")
        self.studio.jobs[job["studio_job_id"]].update(status="done", outputs=["renders/out.mp4"])

        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.wait_for_job(job["job_id"], principal="dsh")
        self.assertEqual(ctx.exception.code, "restore_failed")
        saved = self.orch.get_job(job["job_id"])
        self.assertEqual(saved["status"], "done")
        self.assertTrue(saved["artifacts"][0]["exists"])
        self.assertEqual(self.adapter.state, "stopped")

    def test_thermal_requeue_blocks_premature_llm_restore(self) -> None:
        self.orch.set_preempt_allowed("atomicchat-fp8", True, "test")
        job = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_video",
            model_id="fasth3",
            caller_params={"prompt": "hot clip"},
        )
        # Simulate Studio ThermalStop cancelling original job and auto-requeueing a NEW job_id!
        self.studio.jobs[job["studio_job_id"]]["status"] = "cancelled"
        self.studio.jobs["thermal-retry-1"] = {"id": "thermal-retry-1", "kind": "video", "status": "queued", "outputs": []}

        with self.assertRaises(OrchestratorError) as ctx:
            self.orch.wait_for_job(job["job_id"], principal="dsh")
        self.assertEqual(ctx.exception.code, "restore_failed")
        op = self.store.get_operation(job["pause_operation_id"])
        self.assertEqual(op["state"], "release_unconfirmed")
        self.assertEqual(self.adapter.restore_calls, 0)
        self.assertEqual(self.orch.get_job(job["job_id"])["cancel_source"], "external_or_unknown")


if __name__ == "__main__":
    unittest.main()
