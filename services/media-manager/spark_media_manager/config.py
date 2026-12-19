"""Configuration and default registries for Spark Media Manager."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "floor_mb": 12454,
    "warn_mb": 18681,
    "max_pause_s": 900,
    "release_confirm_timeout_s": 90,
    "recheck_interval_s": 30,
    "idempotency_ttl_s": 86400,
    "quiet_samples": 2,
    "quiet_interval_s": 1.5,
    "job_wait_default_s": 600,
    "job_wait_poll_s": 1.0,
    "restore_wait_timeout_s": 240,
}

DEFAULT_MEDIA_MODELS: list[dict[str, Any]] = [
    {
        "model_id": "flux3k-fast",
        "kind": "image",
        "display_name": "FLUX3-K Fast",
        "module": "comfy",
        "studio_target": {"endpoint": "jobs", "kind": "scout", "image_model": "flux3k-fast"},
        "load_policy": "shared_module",
        "idle_unload_s": None,
        "enabled": True,
        "mcp_core": True,
        "estimated_need_mb": 34000,
    },
    {
        "model_id": "fasth3",
        "kind": "video",
        "display_name": "FastH3 (TensorFold int8)",
        "module": "comfy",
        "studio_target": {"endpoint": "jobs", "kind": "video", "default_quality": "fh8"},
        "load_policy": "shared_module",
        "idle_unload_s": None,
        "enabled": True,
        "mcp_core": True,
        "estimated_need_mb": 72000,
    },
    {
        "model_id": "drama-3",
        "kind": "voice",
        "display_name": "Fish Audio Drama 3",
        "module": "voice",
        "studio_target": {"endpoint": "voice_takes"},
        "load_policy": "lazy_on_demand",
        "idle_unload_s": 300,
        "enabled": True,
        "mcp_core": True,
        "estimated_need_mb": 42000,
    },
    {
        "model_id": "yue2-3b",
        "kind": "music",
        "display_name": "YuE2 3B",
        "module": "music",
        "studio_target": {"endpoint": "music_takes", "engine": "yue2"},
        "load_policy": "lazy_on_demand",
        "idle_unload_s": 300,
        "enabled": True,
        "mcp_core": False,
        "estimated_need_mb": 20000,
    },
    {
        "model_id": "music3",
        "kind": "music",
        "display_name": "MiniMax-Music3",
        "module": "music",
        "studio_target": {"endpoint": "music_takes", "engine": "music3"},
        "load_policy": "lazy_on_demand",
        "idle_unload_s": 300,
        "enabled": True,
        "mcp_core": False,
        "estimated_need_mb": 26000,
    },
    {
        "model_id": "sfx-foley",
        "kind": "sound",
        "display_name": "Sound-Comfy (SFX / Foley)",
        "module": "comfy",
        "studio_target": {"endpoint": "jobs", "kind": "sfx"},
        "load_policy": "shared_module",
        "idle_unload_s": None,
        "enabled": True,
        "mcp_core": False,
        "estimated_need_mb": 18000,
    },
]

DEFAULT_LLM_DEPLOYMENTS: list[dict[str, Any]] = [
    {
        "deployment_id": "atomicchat-fp8",
        "display_name": "AtomicChat-FP8 (vLLM)",
        "kind": "container",
        "host": "spark-e4ee",
        "port": 4100,
        "container_name": "qwen4-35b-atomic-fp8-vllm",
        "container_id": "384d2ff629b12cf883e02f67e2664a7c97a6a0f810ee242173d071e9dbc0d4d0",
        "image_digest": "vllm/vllm-openai:qwen4-arm64-cu132@sha256:d835af2c76ac370346ada7d8e8e61152fbf0a401b03f7732be3039fb49951d67",
        "launch_dir": "/home/harry_dgx01/sparkdash-models/qwen4-35b-atomic-fp8",
        "start_script": "/home/harry_dgx01/sparkdash-models/qwen4-35b-atomic-fp8/start.sh",
        "stop_script": "/home/harry_dgx01/sparkdash-models/qwen4-35b-atomic-fp8/stop.sh",
        "health_url": "http://127.0.0.1:4100/v1/models",
        "metrics_url": "http://127.0.0.1:4100/metrics",
        "model_aliases": ["AtomicChat-FP8", "dgx-spark/AtomicChat-FP8", "qwen4-35b-atomic-fp8"],
        "min_restore_mem_mb": 92160,
        "allow_media_preempt": False,
        "enabled": True,
    },
    {
        "deployment_id": "qwen4-35b-dflash2",
        "display_name": "Qwen4-35B-A3B DFlash2 (vLLM)",
        "kind": "container",
        "host": "spark-e4ee",
        "port": 4100,
        "container_name": "qwen4-35b-fp8-vllm",
        "container_id": "72aad64d5bdabe97a8efc2597bcceab4d2637c1b73fb448316fbf3e8cfc025d3",
        "image_digest": "vllm/vllm-openai:qwen4-arm64-cu132@sha256:d835af2c76ac370346ada7d8e8e61152fbf0a401b03f7732be3039fb49951d67",
        "launch_dir": "/home/harry_dgx01/sparkdash-models/qwen4-35b-dflash2",
        "start_script": "/home/harry_dgx01/sparkdash-models/qwen4-35b-dflash2/start.sh",
        "stop_script": "/home/harry_dgx01/sparkdash-models/qwen4-35b-dflash2/stop.sh",
        "health_url": "http://127.0.0.1:4100/v1/models",
        "metrics_url": "http://127.0.0.1:4100/metrics",
        "model_aliases": ["qwen4-35b-dflash2", "qwen4-35b-fp8"],
        "min_restore_mem_mb": 92160,
        "allow_media_preempt": False,
        "enabled": True,
    },
    {
        "deployment_id": "deepseek-v4.1-flash-cloud",
        "display_name": "DeepSeek V4.1 Flash (Cloud API)",
        "kind": "external-readonly",
        "host": "external",
        "endpoint": "https://api.deepseek.com/v1",
        "model_aliases": [
            "deepseek/deepseek-flash",
            "magpie/deepseek/deepseek-flash",
            "deepseek-flash",
            "deepseek-v4.1-flash",
            "openrouter/deepseek/deepseek-v4.1-flash-1017:batch",
        ],
        "allow_media_preempt": False,
        "enabled": True,
    },
    {
        "deployment_id": "deepseek-v4.1-flash-tp2",
        "display_name": "DeepSeek V4.1 Flash (2×Spark TP2)",
        "kind": "tp2-group",
        "host": "tp2-unconfigured",
        "allow_media_preempt": False,
        "enabled": False,
        "disabled_reason": "Not deployed on this host (no scripts/local.sh or second Spark).",
    },
]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class TokenEntry:
    principal: str
    role: str  # "admin" | "agent"
    sha256: str


@dataclass
class ManagerConfig:
    bind_host: str = "127.0.0.1"
    bind_port: int = 7880
    studio_url: str = "http://127.0.0.1:7870"
    studio_pack: str = "/home/harry_dgx01/Imagination-Studio"
    studio_home: str = "/home/harry_dgx01/ImaginationStudio"
    comfy_url: str = "http://127.0.0.1:8190"
    state_dir: str = "/home/harry_dgx01/.local/state/spark-media-manager"
    state_db: str = "/home/harry_dgx01/.local/state/spark-media-manager/state.db"
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost", "::1"])
    tokens_file: str = ""
    thresholds: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    media_models: list[dict[str, Any]] = field(default_factory=lambda: [dict(m) for m in DEFAULT_MEDIA_MODELS])
    llm_deployments: list[dict[str, Any]] = field(default_factory=lambda: [dict(d) for d in DEFAULT_LLM_DEPLOYMENTS])
    tokens: list[TokenEntry] = field(default_factory=list)
    host_name: str = "spark-e4ee"

    def model_by_id(self, model_id: str) -> dict[str, Any] | None:
        for item in self.media_models:
            if item["model_id"] == model_id:
                return item
        return None

    def shared_models(self, module_name: str) -> list[str]:
        return [m["model_id"] for m in self.media_models if m.get("module") == module_name]

    def deployment_by_id(self, deployment_id: str) -> dict[str, Any] | None:
        for item in self.llm_deployments:
            if item["deployment_id"] == deployment_id:
                return item
        return None

    def resolve_deployment_by_model(self, model_or_endpoint: str) -> str | None:
        needle = (model_or_endpoint or "").strip().lower()
        if not needle:
            return None
        for dep in self.llm_deployments:
            if dep["deployment_id"].lower() == needle:
                return dep["deployment_id"]
            for alias in dep.get("model_aliases") or ():
                if alias.lower() == needle:
                    return dep["deployment_id"]
            endpoint = str(dep.get("endpoint") or "").lower()
            if endpoint and endpoint.rstrip("/") == needle.rstrip("/"):
                return dep["deployment_id"]
            port = dep.get("port")
            if port and (f":{port}" in needle and ("127.0.0.1" in needle or "localhost" in needle or "spark-e4ee" in needle)):
                if dep.get("enabled", True):
                    return dep["deployment_id"]
        return None


def load_tokens(tokens_file: str | Path) -> list[TokenEntry]:
    path = Path(tokens_file)
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries: list[TokenEntry] = []
    for row in raw.get("tokens", []):
        if row.get("sha256") and row.get("principal") and row.get("role") in ("admin", "agent"):
            entries.append(TokenEntry(principal=str(row["principal"]), role=str(row["role"]), sha256=str(row["sha256"])))
    return entries


def load_config(config_path: str | Path | None = None) -> ManagerConfig:
    if not config_path:
        cfg = ManagerConfig()
        env_tokens = os.environ.get("MEDIA_MANAGER_TOKENS_FILE")
        if env_tokens:
            cfg.tokens_file = env_tokens
            cfg.tokens = load_tokens(env_tokens)
        return cfg

    data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    thresholds = dict(DEFAULT_THRESHOLDS)
    thresholds.update(data.get("thresholds") or {})
    state_dir = str(data.get("state_dir") or DEFAULT_THRESHOLDS.get("state_dir") or "/home/harry_dgx01/.local/state/spark-media-manager")
    cfg = ManagerConfig(
        bind_host=str(data.get("bind_host") or "127.0.0.1"),
        bind_port=int(data.get("bind_port") or 7880),
        studio_url=str(data.get("studio_url") or "http://127.0.0.1:7870").rstrip("/"),
        studio_pack=str(data.get("studio_pack") or "/home/harry_dgx01/Imagination-Studio"),
        studio_home=str(data.get("studio_home") or "/home/harry_dgx01/ImaginationStudio"),
        comfy_url=str(data.get("comfy_url") or "http://127.0.0.1:8190").rstrip("/"),
        state_dir=state_dir,
        state_db=str(data.get("state_db") or str(Path(state_dir) / "state.db")),
        allowed_hosts=list(data.get("allowed_hosts") or ["127.0.0.1", "localhost", "::1"]),
        tokens_file=str(data.get("tokens_file") or ""),
        thresholds=thresholds,
        media_models=list(data.get("media_models") or [dict(m) for m in DEFAULT_MEDIA_MODELS]),
        llm_deployments=list(data.get("llm_deployments") or [dict(d) for d in DEFAULT_LLM_DEPLOYMENTS]),
        host_name=str(data.get("host_name") or "spark-e4ee"),
    )
    if cfg.tokens_file:
        cfg.tokens = load_tokens(cfg.tokens_file)
    for row in data.get("tokens") or []:
        if row.get("sha256") and row.get("principal") and row.get("role") in ("admin", "agent"):
            cfg.tokens.append(TokenEntry(principal=str(row["principal"]), role=str(row["role"]), sha256=str(row["sha256"])))
    return cfg
