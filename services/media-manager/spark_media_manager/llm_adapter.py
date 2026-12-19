"""LLM deployment adapters — external readonly and registered Docker launcher containers."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .studio_adapter import read_proc_meminfo_mb

VLLM_RUNNING_RE = re.compile(r"^vllm:num_requests_running(?:\{[^}]*\})?\s+([0-9eE+\-.]+)", re.M)
VLLM_WAITING_RE = re.compile(r"^vllm:num_requests_waiting(?:\{[^}]*\})?\s+([0-9eE+\-.]+)", re.M)


def parse_vllm_in_flight(metrics_text: str) -> int | None:
    """Return running + waiting count from vLLM Prometheus /metrics, or None if unavailable."""
    running_vals = [float(x) for x in VLLM_RUNNING_RE.findall(metrics_text)]
    waiting_vals = [float(x) for x in VLLM_WAITING_RE.findall(metrics_text)]
    if not running_vals and not waiting_vals:
        return None
    total = sum(running_vals) + sum(waiting_vals)
    return max(0, int(round(total)))


class LlmAdapter:
    def __init__(self, deployment: dict[str, Any]) -> None:
        self.deployment = deployment

    @property
    def deployment_id(self) -> str:
        return str(self.deployment["deployment_id"])

    def inspect(self) -> dict[str, Any]:
        raise NotImplementedError

    def wait_quiet(self, samples: int, interval_s: float) -> dict[str, Any]:
        raise NotImplementedError

    def prepare_stop(self, operation_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def stop(self, proof: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def wait_released(self, proof: dict[str, Any], min_available_mb: int, timeout_s: float) -> dict[str, Any]:
        raise NotImplementedError

    def restore(self, proof: dict[str, Any], logs_dir: Path, timeout_s: float) -> dict[str, Any]:
        raise NotImplementedError

    def identity_matches(self, expected_identity: dict[str, Any] | None) -> bool:
        if not expected_identity:
            return False
        cur = self.inspect()
        cur_id = cur.get("identity") or {}
        for k in ("container_id", "image_digest"):
            if expected_identity.get(k) and cur_id.get(k) != expected_identity.get(k):
                return False
        return True


class ExternalReadonlyAdapter(LlmAdapter):
    def inspect(self) -> dict[str, Any]:
        return {
            "deployment_id": self.deployment_id,
            "state": "external",
            "healthy": None,
            "in_flight": None,
            "can_stop_safely": False,
            "identity": {"kind": "external-readonly", "endpoint": self.deployment.get("endpoint")},
            "reason": "External deployment is read-only and never paused.",
        }

    def wait_quiet(self, samples: int, interval_s: float) -> dict[str, Any]:
        return {"ok": False, "reason": "External deployment cannot be paused."}

    def prepare_stop(self, operation_id: str) -> dict[str, Any]:
        return {"ok": False, "reason": "External deployment cannot be paused.", "proof": None}

    def stop(self, proof: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "reason": "External deployment cannot be paused."}

    def wait_released(self, proof: dict[str, Any], min_available_mb: int, timeout_s: float) -> dict[str, Any]:
        return {"released": False, "evidence": {"reason": "External deployment cannot be paused."}}

    def restore(self, proof: dict[str, Any], logs_dir: Path, timeout_s: float) -> dict[str, Any]:
        return {"ok": False, "reason": "External deployment has no restore step.", "restored_state": "external"}


class DockerLauncherAdapter(LlmAdapter):
    def _docker_inspect(self) -> dict[str, Any] | None:
        target = str(self.deployment.get("container_name") or self.deployment.get("container_id") or "")
        if not target:
            return None
        try:
            proc = subprocess.run(
                ["docker", "inspect", target],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode != 0:
                return None
            arr = json.loads(proc.stdout)
            return arr[0] if isinstance(arr, list) and arr else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    def _port_listening(self, port: int) -> bool | None:
        try:
            proc = subprocess.run(
                ["ss", "-H", "-lnt", f"sport = :{port}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                return None
            return bool(proc.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _gpu_compute_apps(self) -> list[str] | None:
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                return None
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and "No running" not in ln]
            return lines
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _http_get_text(self, url: str, timeout_s: float = 3.0) -> tuple[int | None, str]:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except (OSError, urllib.error.URLError):
            return None, ""

    def inspect(self) -> dict[str, Any]:
        info = self._docker_inspect()
        if info is None:
            return {
                "deployment_id": self.deployment_id,
                "state": "unknown",
                "healthy": False,
                "in_flight": None,
                "can_stop_safely": False,
                "identity": None,
                "reason": "Container inspect failed.",
            }
        state_obj = info.get("State") or {}
        running = bool(state_obj.get("Running"))
        container_id = str(info.get("Id") or "")
        image_digest = str((info.get("Config") or {}).get("Image") or "")
        expected_id = str(self.deployment.get("container_id") or "")
        expected_img = str(self.deployment.get("image_digest") or "")
        id_ok = (not expected_id or container_id == expected_id) and (not expected_img or image_digest == expected_img)
        port = int(self.deployment.get("port") or 0)
        port_up = self._port_listening(port) if port else None

        healthy = False
        in_flight: int | None = None
        if running:
            code, _ = self._http_get_text(str(self.deployment.get("health_url") or ""), timeout_s=3.0)
            healthy = code == 200
            m_url = str(self.deployment.get("metrics_url") or "")
            if m_url:
                m_code, m_text = self._http_get_text(m_url, timeout_s=3.0)
                if m_code == 200:
                    in_flight = parse_vllm_in_flight(m_text)
        else:
            in_flight = 0

        state = "running" if running else "stopped"
        can_stop = running and id_ok and (in_flight == 0)
        reason = None
        if not id_ok:
            reason = "Container ID or image digest does not match registered identity."
        elif running and in_flight is None:
            reason = "Cannot prove idle: vLLM /metrics in-flight counter unreadable."
        elif running and in_flight and in_flight > 0:
            reason = f"{in_flight} request(s) currently in flight."

        return {
            "deployment_id": self.deployment_id,
            "state": state,
            "healthy": healthy,
            "in_flight": in_flight,
            "port_listening": port_up,
            "can_stop_safely": can_stop,
            "identity": {
                "kind": "container",
                "container_name": self.deployment.get("container_name"),
                "container_id": container_id,
                "image_digest": image_digest,
                "started_at": state_obj.get("StartedAt"),
            },
            "reason": reason,
        }

    def wait_quiet(self, samples: int = 2, interval_s: float = 1.5) -> dict[str, Any]:
        """Confirm in_flight == 0 across multiple consecutive probes (quiet check)."""
        needed = max(1, int(samples))
        history: list[dict[str, Any]] = []
        for idx in range(needed):
            snap = self.inspect()
            history.append({"state": snap["state"], "in_flight": snap["in_flight"], "healthy": snap["healthy"]})
            if snap["state"] != "running":
                return {"ok": False, "reason": f"Deployment is {snap['state']}, not running.", "samples": history}
            if not snap.get("can_stop_safely"):
                return {"ok": False, "reason": snap.get("reason") or "Deployment is not provably idle.", "samples": history}
            if idx + 1 < needed:
                time.sleep(max(0.05, interval_s))
        return {"ok": True, "samples": history}

    def prepare_stop(self, operation_id: str) -> dict[str, Any]:
        snap = self.inspect()
        if snap["state"] != "running":
            return {"ok": False, "reason": f"Deployment is {snap['state']}, not running.", "proof": None}
        if not snap.get("can_stop_safely"):
            return {"ok": False, "reason": snap.get("reason") or "Cannot pause safely.", "proof": None}
        proof = {
            "operation_id": operation_id,
            "deployment_id": self.deployment_id,
            "before_state": snap["state"],
            "identity": {
                "kind": "container",
                "container_name": snap["identity"]["container_name"],
                "container_id": snap["identity"]["container_id"],
                "image_digest": snap["identity"]["image_digest"],
            },
            "port": self.deployment.get("port"),
            "stop_script": self.deployment.get("stop_script"),
            "start_script": self.deployment.get("start_script"),
            "min_restore_mem_mb": int(self.deployment.get("min_restore_mem_mb") or 92160),
        }
        return {"ok": True, "reason": None, "proof": proof}

    def stop(self, proof: dict[str, Any]) -> dict[str, Any]:
        script = Path(str(proof.get("stop_script") or self.deployment.get("stop_script") or ""))
        if not script.is_file():
            return {"ok": False, "reason": f"Registered stop script missing: {script}"}
        try:
            proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "reason": f"stop.sh failed: {exc}"}
        if proc.returncode != 0:
            return {"ok": False, "reason": f"stop.sh exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"}
        return {"ok": True, "reason": None}

    def wait_released(self, proof: dict[str, Any], min_available_mb: int, timeout_s: float = 90.0) -> dict[str, Any]:
        deadline = time.monotonic() + max(1.0, timeout_s)
        port = int(proof.get("port") or self.deployment.get("port") or 0)
        last: dict[str, Any] = {}
        while time.monotonic() <= deadline:
            info = self._docker_inspect()
            running = bool((info or {}).get("State", {}).get("Running")) if info else True
            port_up = self._port_listening(port) if port else False
            mem = read_proc_meminfo_mb()
            avail = mem.get("MemAvailable")
            gpu_apps = self._gpu_compute_apps()
            last = {
                "container_running": running,
                "port_listening": port_up,
                "available_mb": avail,
                "free_mb": mem.get("MemFree"),
                "gpu_apps": gpu_apps,
            }
            mem_ok = avail is None or avail >= min_available_mb
            gpu_ok = gpu_apps is None or len(gpu_apps) == 0
            if (not running) and (not port_up) and mem_ok and gpu_ok:
                return {"released": True, "evidence": last}
            time.sleep(1.0)
        return {"released": False, "evidence": last}

    def restore(self, proof: dict[str, Any], logs_dir: Path, timeout_s: float = 240.0) -> dict[str, Any]:
        expected = proof.get("identity") or {}
        if not self.identity_matches(expected):
            return {"ok": False, "reason": "Deployment identity changed; refusing automatic restore.", "restored_state": "unknown"}
        cur = self.inspect()
        if cur["state"] == "running":
            return {"ok": True, "reason": "Already running.", "restored_state": "running", "already_running": True}
        mem = read_proc_meminfo_mb()
        min_mem = int(proof.get("min_restore_mem_mb") or self.deployment.get("min_restore_mem_mb") or 0)
        if mem.get("MemAvailable") is not None and mem["MemAvailable"] < min_mem:
            return {
                "ok": False,
                "reason": f"Insufficient MemAvailable ({mem['MemAvailable']} MB < required {min_mem} MB) to restore {self.deployment_id}.",
                "restored_state": "stopped",
            }
        script = Path(str(proof.get("start_script") or self.deployment.get("start_script") or ""))
        if not script.is_file():
            return {"ok": False, "reason": f"Registered start script missing: {script}", "restored_state": "stopped"}

        logs_dir.mkdir(parents=True, exist_ok=True)
        op_id = str(proof.get("operation_id") or int(time.time()))
        log_path = logs_dir / f"restore-{op_id}.log"
        # start.sh blocks in `docker wait`; spawn detached with stdio redirected so Media Manager stays responsive.
        try:
            with open(log_path, "ab") as log_file, open(os.devnull, "rb") as devnull:
                subprocess.Popen(
                    ["bash", str(script)],
                    cwd=str(script.parent),
                    stdin=devnull,
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,
                )
        except OSError as exc:
            return {"ok": False, "reason": f"Failed to launch start.sh: {exc}", "restored_state": "stopped"}

        deadline = time.monotonic() + max(5.0, timeout_s)
        while time.monotonic() <= deadline:
            snap = self.inspect()
            if snap["state"] == "running" and snap["healthy"]:
                return {"ok": True, "reason": None, "restored_state": "running", "log_path": str(log_path)}
            time.sleep(2.0)
        return {"ok": False, "reason": f"Timed out waiting for {self.deployment_id} to become healthy (log: {log_path}).", "restored_state": "unknown"}


def build_adapter(deployment: dict[str, Any]) -> LlmAdapter:
    kind = deployment.get("kind")
    if kind == "container":
        return DockerLauncherAdapter(deployment)
    return ExternalReadonlyAdapter(deployment)
