"""Tests for store persistence, seed-before-hash idempotency, single-flight, and log redaction."""
from __future__ import annotations

import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from spark_media_manager.orchestrator import Orchestrator
from spark_media_manager.store import StateStore, sanitize_mapping

from .helpers import FakeLlmAdapter, FakeStudio, make_test_config


class StoreIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_test_config(Path(self.tmp.name))
        self.store = StateStore(self.cfg.state_db)
        self.studio = FakeStudio(Path(self.cfg.studio_home))
        self.adapter = FakeLlmAdapter(self.cfg.llm_deployments[0])
        self.adapter.state = "stopped"
        self.orch = Orchestrator(
            self.cfg,
            self.store,
            self.studio,
            adapters={"atomicchat-fp8": self.adapter},
            meminfo_fn=lambda: {"MemAvailable": 118000, "MemFree": 80000},
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_retry_without_seed_deduplicates_before_server_seed_generation(self) -> None:
        r1 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "a red mug"},
        )
        r2 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "a red mug"},
        )
        self.assertEqual(r1["job_id"], r2["job_id"])
        self.assertFalse(r1["idempotency"]["deduplicated"])
        self.assertTrue(r2["idempotency"]["deduplicated"])
        self.assertEqual(r1["seed"], r2["seed"])
        self.assertIsNotNone(r1["seed"])
        self.assertEqual(self.studio.submit_count, 1)

    def test_different_seed_or_explicit_key_creates_new_job(self) -> None:
        r1 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "a red mug", "seed": 11},
        )
        r2 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "a red mug", "seed": 22},
        )
        r3 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "a red mug", "seed": 22},
            explicit_idempotency_key="regen-1",
        )
        self.assertEqual(len({r1["job_id"], r2["job_id"], r3["job_id"]}), 3)
        self.assertEqual(r3["idempotency"]["key_source"], "explicit")
        self.assertEqual(self.studio.submit_count, 3)

    def test_concurrent_same_key_single_flight(self) -> None:
        def call() -> str:
            return self.orch.submit_job(
                principal="dsh",
                tool_name="studio_generate_image",
                model_id="flux3k-fast",
                caller_params={"prompt": "single flight test"},
            )["job_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(lambda _: call(), range(6)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.studio.submit_count, 1)

    def test_active_key_never_expires(self) -> None:
        self.cfg.thresholds["idempotency_ttl_s"] = 0
        r1 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "still running"},
        )
        r2 = self.orch.submit_job(
            principal="dsh",
            tool_name="studio_generate_image",
            model_id="flux3k-fast",
            caller_params={"prompt": "still running"},
        )
        self.assertEqual(r1["job_id"], r2["job_id"])
        self.assertTrue(r2["idempotency"]["deduplicated"])

    def test_event_sanitization_redacts_prompts_and_tokens(self) -> None:
        clean = sanitize_mapping({"prompt": "secret prompt", "text": "private voice", "api_key": "sk-123", "model": "flux3k-fast"})
        self.assertEqual(clean["prompt"], "<redacted>")
        self.assertEqual(clean["text"], "<redacted>")
        self.assertEqual(clean["api_key"], "<redacted>")
        self.assertEqual(clean["model"], "flux3k-fast")


if __name__ == "__main__":
    unittest.main()
