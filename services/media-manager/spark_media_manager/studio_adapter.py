"""Imagination Studio adapter — maps Studio's real HTTP APIs and module lifecycle."""
from __future__ import annotations

import json
import mimetypes
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import ManagerConfig


class StudioError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, rejected: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.rejected = rejected


def read_proc_meminfo_mb() -> dict[str, int]:
    """Read MemAvailable/MemFree/MemTotal from /proc/meminfo when available (Linux)."""
    p = Path("/proc/meminfo")
    if not p.is_file():
        return {}
    out: dict[str, int] = {}
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:", "MemFree:")):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    out[parts[0].rstrip(":")] = int(parts[1]) // 1024
    except OSError:
        return {}
    return out


class StudioAdapter:
    def __init__(self, config: ManagerConfig, timeout_s: float = 30.0) -> None:
        self.config = config
        self.timeout_s = timeout_s
        self.studio_home = Path(config.studio_home)
        self.studio_pack = Path(config.studio_pack)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        url = self.config.studio_url.rstrip("/") + path
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        key_file = self.studio_home / "access-key"
        if "127.0.0.1" not in url and "localhost" not in url and key_file.is_file():
            try:
                headers["X-Studio-Key"] = key_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            rejected = exc.code in (400, 404, 409, 422, 429, 501)
            raise StudioError(f"Studio {method} {path} returned HTTP {exc.code}: {detail}", status=exc.code, rejected=rejected) from None
        except (OSError, ValueError) as exc:
            raise StudioError(f"Studio {method} {path} failed: {exc}", status=None, rejected=False) from None

    def get_state(self) -> dict[str, Any]:
        return self._request("GET", "/api/state", timeout=10.0)

    def get_memory(self) -> dict[str, Any]:
        return self._request("GET", "/api/memory", timeout=10.0)

    def list_jobs(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/api/jobs", timeout=10.0)
        return res if isinstance(res, list) else []

    def get_job(self, studio_job_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/api/jobs/{studio_job_id}", timeout=10.0)
        except StudioError as exc:
            if exc.status == 404:
                return None
            raise

    def submit_job(self, model_cfg: dict[str, Any], params: dict[str, Any], title: str) -> dict[str, Any]:
        target = model_cfg["studio_target"]
        endpoint = target["endpoint"]
        if endpoint == "voice_takes":
            body: dict[str, Any] = {"text": params["text"], "title": title}
            if params.get("seed") is not None:
                body["seed"] = params["seed"]
            return self._request("POST", "/api/voice/takes", body, timeout=30.0)
        if endpoint == "music_takes":
            body = {
                "caption": params.get("caption", ""),
                "lyrics": params.get("lyrics", ""),
                "seconds": params.get("seconds", 30),
                "engine": params.get("engine") or target.get("engine") or "yue2",
                "title": title,
            }
            if params.get("seed") is not None:
                body["seed"] = params["seed"]
            return self._request("POST", "/api/music/takes", body, timeout=30.0)
        # Default: POST /api/jobs
        kind = str(params.get("kind") or target["kind"])
        job_params = {k: v for k, v in params.items() if k != "kind" and v is not None}
        if target.get("image_model"):
            job_params.setdefault("image_model", target["image_model"])
        if kind in ("video", "studio", "long"):
            job_params.setdefault("quality", target.get("default_quality") or "fh8")
            job_params.setdefault("preset", "small")
            job_params.setdefault("seconds", 5)
        if kind == "scout":
            job_params.setdefault("count", 1)
            job_params.setdefault("preset", "small")
        return self._request("POST", "/api/jobs", {"kind": kind, "title": title, "params": job_params}, timeout=30.0)

    def cancel_job(self, studio_job_id: str) -> dict[str, Any] | None:
        try:
            return self._request("POST", f"/api/jobs/{studio_job_id}/cancel", timeout=15.0)
        except StudioError as exc:
            if exc.status == 404:
                return None
            raise

    def release_modules(self, modules: list[str] | None = None, why: str = "media-manager release") -> dict[str, Any]:
        body: dict[str, Any] = {"why": why[:200]}
        if modules is not None:
            body["modules"] = list(modules)
        return self._request("POST", "/api/memory/release", body, timeout=90.0)

    def comfy_reachable(self) -> bool:
        try:
            req = urllib.request.Request(self.config.comfy_url + "/system_stats", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return 200 <= resp.status < 300
        except OSError:
            return False

    def start_module(self, module_name: str, wait_s: float = 60.0) -> dict[str, Any]:
        if module_name == "comfy":
            script = self.studio_pack / "spark" / "comfy.sh"
            if not script.is_file():
                raise StudioError(f"comfy script not found: {script}", rejected=True)
            proc = subprocess.run(["bash", str(script), "start"], capture_output=True, text=True, timeout=30, check=False)
            if proc.returncode != 0:
                raise StudioError(f"comfy start failed: {(proc.stderr or proc.stdout).strip()[:300]}")
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if self.comfy_reachable():
                    return {"module": "comfy", "state": "ready", "note": "ComfyUI process started (models load lazily on first job)."}
                time.sleep(1.0)
            return {"module": "comfy", "state": "starting", "note": "ComfyUI launch command succeeded; port not yet reachable."}
        if module_name in ("voice", "music"):
            return {
                "module": module_name,
                "state": "lazy_on_demand",
                "note": f"Studio has no HTTP warmup endpoint for {module_name}; weights load automatically on first job and unload after 300s idle.",
            }
        raise StudioError(f"module {module_name} is not managed by Media Manager", rejected=True)

    def resolve_artifact_path(self, rel_path: str) -> Path:
        """Reject absolute paths, traversal (..), and symlinks escaping studio_home."""
        clean = str(rel_path or "").strip()
        if not clean or clean.startswith("/") or clean.startswith("\\"):
            raise StudioError("invalid artifact path", status=400, rejected=True)
        root = self.studio_home.resolve()
        candidate = (root / clean).resolve()
        try:
            rel = candidate.relative_to(root)
        except ValueError:
            raise StudioError("artifact path escapes studio home", status=403, rejected=True) from None
        if any(part.startswith(".") for part in rel.parts):
            raise StudioError("hidden artifact files are forbidden", status=403, rejected=True)
        return candidate

    def build_artifact_records(self, studio_job: dict[str, Any]) -> list[dict[str, Any]]:
        outputs = studio_job.get("outputs") or []
        records: list[dict[str, Any]] = []
        for idx, item in enumerate(outputs):
            rel = item if isinstance(item, str) else str(item.get("path") or "")
            if not rel:
                continue
            exists = False
            size_bytes = None
            mime = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            try:
                resolved = self.resolve_artifact_path(rel)
                if resolved.is_file():
                    exists = True
                    size_bytes = resolved.stat().st_size
            except StudioError:
                pass
            records.append(
                {
                    "index": idx,
                    "path": rel,
                    "local_path": str((self.studio_home / rel)) if exists else None,
                    "mime": mime,
                    "size_bytes": size_bytes,
                    "exists": exists,
                }
            )
        return records

    def probe_models(self) -> dict[str, Any]:
        observed_at = time.time()
        try:
            state = self.get_state()
            memory = self.get_memory()
            jobs = self.list_jobs()
            studio_ok = True
            studio_error = None
        except StudioError as exc:
            state, memory, jobs = {}, {}, []
            studio_ok = False
            studio_error = str(exc)

        modules_by_name = {m["name"]: m for m in (memory.get("modules") or []) if isinstance(m, dict) and m.get("name")}
        active_jobs = [j for j in jobs if j.get("status") in ("queued", "running")]
        image_ids = {m.get("id") for m in (state.get("image_models") or []) if isinstance(m, dict)}
        music_engines = (state.get("music") or {}).get("engines") or {}

        models_out: list[dict[str, Any]] = []
        for cfg in self.config.media_models:
            mod_name = cfg["module"]
            mod_info = modules_by_name.get(mod_name) or {}
            shared = self.config.shared_models(mod_name)
            if not studio_ok:
                status = "unknown"
                available = None
                busy_reason = studio_error
            else:
                kind = cfg["kind"]
                if kind == "image":
                    available = cfg["model_id"] in image_ids
                elif kind == "video":
                    available = bool(state.get("presets"))
                elif kind == "voice":
                    available = bool((state.get("voice") or {}).get("available"))
                elif kind == "music":
                    eng = cfg["studio_target"].get("engine")
                    available = bool((music_engines.get(eng) or {}).get("available"))
                elif kind == "sound":
                    available = bool((self.studio_pack / "app" / "sound.py").is_file())
                else:
                    available = False

                mod_jobs = [j for j in active_jobs if self._job_uses_module(j.get("kind", ""), mod_name)]
                if mod_jobs:
                    status = "busy"
                    busy_reason = f"{len(mod_jobs)} active Studio job(s) using module '{mod_name}'"
                elif mod_info.get("loaded"):
                    status = "ready"
                    busy_reason = None
                else:
                    status = "stopped"
                    busy_reason = None if available else "Model reported unavailable by Studio"

            models_out.append(
                {
                    "model_id": cfg["model_id"],
                    "kind": cfg["kind"],
                    "display_name": cfg["display_name"],
                    "module": mod_name,
                    "shared_with": [x for x in shared if x != cfg["model_id"]],
                    "load_policy": cfg["load_policy"],
                    "idle_unload_s": cfg.get("idle_unload_s"),
                    "enabled": bool(cfg.get("enabled", True)),
                    "mcp_core": bool(cfg.get("mcp_core", False)),
                    "available": available,
                    "status": status,
                    "loaded": bool(mod_info.get("loaded")) if studio_ok else None,
                    "held_mb": mod_info.get("held_mb") if studio_ok else None,
                    "idle": mod_info.get("idle") if studio_ok else None,
                    "busy_reason": busy_reason,
                    "observed_at": observed_at,
                }
            )

        return {
            "studio_ok": studio_ok,
            "studio_error": studio_error,
            "studio_version": state.get("version"),
            "engine": state.get("engine"),
            "memory": {
                "available_mb": memory.get("available_mb"),
                "total_mb": memory.get("total_mb"),
                "floor_mb": memory.get("floor_mb"),
                "headroom_mb": memory.get("headroom_mb"),
                "releasable_mb": memory.get("releasable_mb"),
                "modules": memory.get("modules") or [],
            } if studio_ok else None,
            "active_studio_jobs": len(active_jobs),
            "models": models_out,
            "observed_at": observed_at,
        }

    @staticmethod
    def _job_uses_module(job_kind: str, module_name: str) -> bool:
        if job_kind == "voice":
            return module_name == "voice"
        if job_kind == "music":
            return module_name == "music"
        if job_kind in ("export", "soundtrack", "qa", "train", "finish", "graphics", "hlg", "beats"):
            return False
        return module_name == "comfy"
