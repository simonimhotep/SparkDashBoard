"""Shared fake Studio and fake LLM adapters for isolated Media Manager unit tests."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from spark_media_manager.config import ManagerConfig, TokenEntry, hash_token
from spark_media_manager.llm_adapter import LlmAdapter
from spark_media_manager.studio_adapter import StudioError


class FakeStudio:
    def __init__(self, studio_home: Path) -> None:
        self.studio_home = studio_home
        self.studio_home.mkdir(parents=True, exist_ok=True)
        self.available_mb = 120000
        self.floor_mb = 12454
        self.modules = {
            "voice": {"name": "voice", "label": "Fish Audio Drama 3", "loaded": False, "held_mb": 0, "idle": False},
            "music": {"name": "music", "label": "the song engine", "loaded": False, "held_mb": 0, "idle": False},
            "comfy": {"name": "comfy", "label": "ComfyUI", "loaded": False, "held_mb": 0, "idle": False},
            "bolt": {"name": "bolt", "label": "Bolt", "loaded": False, "held_mb": 0, "idle": False},
        }
        self.jobs: dict[str, dict[str, Any]] = {}
        self.submit_count = 0
        self.cancel_calls: list[str] = []
        self.release_calls: list[list[str] | None] = []
        self.release_fails = False
        self.cancel_keeps_running = False
        self.submit_error: StudioError | None = None
        self.fail_get_job_404 = False
        self.thermal_requeue_job_id: str | None = None
        self._seq = 0

    def get_state(self) -> dict[str, Any]:
        return {
            "version": "5.0.0",
            "engine": "CUDA · TensorFold int8",
            "presets": {"small": {"size": [864, 480]}},
            "image_models": [{"id": "flux3k-fast", "label": "FLUX3-K Fast"}],
            "voice": {"available": True},
            "music": {"engines": {"yue2": {"available": True}, "music3": {"available": True}}},
        }

    def get_memory(self) -> dict[str, Any]:
        return {
            "available_mb": self.available_mb,
            "total_mb": 124544,
            "floor_mb": self.floor_mb,
            "headroom_mb": self.available_mb - self.floor_mb,
            "releasable_mb": 0,
            "modules": [dict(m) for m in self.modules.values()],
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        return [dict(j) for j in self.jobs.values()]

    def get_job(self, studio_job_id: str) -> dict[str, Any] | None:
        if self.fail_get_job_404:
            return None
        j = self.jobs.get(studio_job_id)
        return dict(j) if j else None

    def submit_job(self, model_cfg: dict[str, Any], params: dict[str, Any], title: str) -> dict[str, Any]:
        if self.submit_error is not None:
            raise self.submit_error
        self._seq += 1
        self.submit_count += 1
        sid = f"1219-120000-{self._seq:06x}"
        j = {"id": sid, "kind": model_cfg["kind"], "status": "queued", "title": title, "params": dict(params), "outputs": []}
        self.jobs[sid] = j
        mod = model_cfg["module"]
        if mod in self.modules:
            self.modules[mod]["loaded"] = True
        return dict(j)

    def cancel_job(self, studio_job_id: str) -> dict[str, Any] | None:
        self.cancel_calls.append(studio_job_id)
        j = self.jobs.get(studio_job_id)
        if not j:
            return None
        if not self.cancel_keeps_running:
            j["status"] = "cancelled"
        return dict(j)

    def release_modules(self, modules: list[str] | None = None, why: str = "") -> dict[str, Any]:
        self.release_calls.append(modules)
        released = []
        if not self.release_fails:
            targets = modules if modules is not None else list(self.modules.keys())
            for name in targets:
                if name in self.modules and self.modules[name]["loaded"]:
                    self.modules[name]["loaded"] = False
                    released.append({"name": name})
        return {"released": released, **self.get_memory()}

    def start_module(self, module_name: str, wait_s: float = 1.0) -> dict[str, Any]:
        if module_name == "comfy":
            self.modules["comfy"]["loaded"] = True
            return {"module": "comfy", "state": "ready", "note": "started"}
        return {"module": module_name, "state": "lazy_on_demand", "note": "lazy"}

    def resolve_artifact_path(self, rel_path: str) -> Path:
        clean = str(rel_path or "").strip()
        if not clean or clean.startswith("/") or clean.startswith("\\"):
            raise StudioError("invalid artifact path", status=400, rejected=True)
        root = self.studio_home.resolve()
        cand = (root / clean).resolve()
        try:
            rel = cand.relative_to(root)
        except ValueError:
            raise StudioError("artifact path escapes studio home", status=403, rejected=True) from None
        if any(p.startswith(".") for p in rel.parts):
            raise StudioError("hidden", status=403, rejected=True)
        return cand

    def build_artifact_records(self, studio_job: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for i, rel in enumerate(studio_job.get("outputs") or []):
            p = self.studio_home / rel
            out.append({"index": i, "path": rel, "local_path": str(p) if p.is_file() else None, "mime": "image/png", "size_bytes": p.stat().st_size if p.is_file() else None, "exists": p.is_file()})
        return out

    def probe_models(self) -> dict[str, Any]:
        return {"studio_ok": True, "studio_error": None, "memory": self.get_memory(), "models": [], "observed_at": 0.0}

    @staticmethod
    def _job_uses_module(job_kind: str, module_name: str) -> bool:
        if job_kind == "voice":
            return module_name == "voice"
        if job_kind == "music":
            return module_name == "music"
        return module_name == "comfy"


class FakeLlmAdapter(LlmAdapter):
    def __init__(self, deployment: dict[str, Any]) -> None:
        super().__init__(deployment)
        self.state = "running"
        self.healthy = True
        self.in_flight: int | None = 0
        self.container_id = deployment.get("container_id", "cid-1")
        self.image_digest = deployment.get("image_digest", "img-1")
        self.stop_calls = 0
        self.restore_calls = 0
        self.restore_fails = False
        self.released = True
        self.on_stop = None
        self.on_restore = None

    def inspect(self) -> dict[str, Any]:
        return {
            "deployment_id": self.deployment_id,
            "state": self.state,
            "healthy": self.healthy if self.state == "running" else False,
            "in_flight": self.in_flight if self.state == "running" else 0,
            "can_stop_safely": self.state == "running" and self.in_flight == 0,
            "identity": {"kind": "container", "container_id": self.container_id, "image_digest": self.image_digest},
            "reason": None if self.in_flight == 0 else "busy",
        }

    def wait_quiet(self, samples: int, interval_s: float) -> dict[str, Any]:
        if self.state != "running":
            return {"ok": False, "reason": "not running"}
        if self.in_flight != 0:
            return {"ok": False, "reason": f"in_flight={self.in_flight}"}
        return {"ok": True}

    def prepare_stop(self, operation_id: str) -> dict[str, Any]:
        return {
            "ok": True,
            "reason": None,
            "proof": {
                "operation_id": operation_id,
                "deployment_id": self.deployment_id,
                "before_state": self.state,
                "identity": {"kind": "container", "container_id": self.container_id, "image_digest": self.image_digest},
                "min_restore_mem_mb": int(self.deployment.get("min_restore_mem_mb", 92160)),
            },
        }

    def stop(self, proof: dict[str, Any]) -> dict[str, Any]:
        self.stop_calls += 1
        self.state = "stopped"
        if self.on_stop:
            self.on_stop()
        return {"ok": True, "reason": None}

    def wait_released(self, proof: dict[str, Any], min_available_mb: int, timeout_s: float) -> dict[str, Any]:
        return {"released": self.released, "evidence": {"available_mb": 118000 if self.released else 10000}}

    def restore(self, proof: dict[str, Any], logs_dir: Path, timeout_s: float) -> dict[str, Any]:
        self.restore_calls += 1
        if self.restore_fails:
            return {"ok": False, "reason": "simulated restore failure", "restored_state": "stopped"}
        self.state = "running"
        self.healthy = True
        if self.on_restore:
            self.on_restore()
        return {"ok": True, "reason": None, "restored_state": "running"}

    def identity_matches(self, expected_identity: dict[str, Any] | None) -> bool:
        if not expected_identity:
            return False
        return expected_identity.get("container_id") == self.container_id and expected_identity.get("image_digest") == self.image_digest


def make_test_config(tmp: Path, admin_token: str = "admin-tok", agent_token: str = "agent-tok") -> ManagerConfig:
    cfg = ManagerConfig(
        bind_host="127.0.0.1",
        bind_port=0,
        studio_home=str(tmp / "studio-home"),
        studio_pack=str(tmp / "studio-pack"),
        state_dir=str(tmp / "state"),
        state_db=str(tmp / "state" / "state.db"),
        thresholds={
            "floor_mb": 12454,
            "warn_mb": 18681,
            "max_pause_s": 5,
            "release_confirm_timeout_s": 2,
            "recheck_interval_s": 30,
            "idempotency_ttl_s": 86400,
            "quiet_samples": 1,
            "quiet_interval_s": 0.05,
            "job_wait_default_s": 5,
            "job_wait_poll_s": 0.05,
            "restore_wait_timeout_s": 5,
        },
        tokens=[
            TokenEntry(principal="sparkdash-admin", role="admin", sha256=hash_token(admin_token)),
            TokenEntry(principal="dsh", role="agent", sha256=hash_token(agent_token)),
        ],
    )
    return cfg
