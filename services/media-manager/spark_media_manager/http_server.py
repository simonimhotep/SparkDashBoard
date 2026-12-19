"""Authenticated loopback HTTP API server for Spark Media Manager."""
from __future__ import annotations

import hmac
import json
import select
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .config import ManagerConfig, TokenEntry, hash_token
from .orchestrator import Orchestrator, OrchestratorError

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB


def _host_without_port(raw_host: str) -> str:
    h = (raw_host or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end != -1 else h
    if ":" in h:
        return h.rsplit(":", 1)[0]
    return h


def _authenticate_token(auth_header: str, tokens: list[TokenEntry]) -> TokenEntry | None:
    if not auth_header.startswith("Bearer "):
        return None
    raw = auth_header[7:].strip()
    if not raw:
        return None
    digest = hash_token(raw)
    for entry in tokens:
        if hmac.compare_digest(digest, entry.sha256):
            return entry
    return None


def _is_socket_closed(sock: Any) -> bool:
    """Non-blocking peek to detect client disconnect during long /wait calls."""
    if sock is None:
        return False
    try:
        readable, _, errored = select.select([sock], [], [sock], 0)
        if errored:
            return True
        if readable:
            data = sock.recv(1, 2)  # MSG_PEEK = 2 on Linux/POSIX
            if data == b"":
                return True
    except OSError:
        return True
    return False


def create_http_server(config: ManagerConfig, orchestrator: Orchestrator) -> ThreadingHTTPServer:
    allowed_hosts = {h.lower() for h in config.allowed_hosts}
    allowed_hosts.update({"127.0.0.1", "localhost", "::1"})

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Do not log request lines with query secrets; emit compact method/path logs only.
            pass

        def _send_json(self, status: int, payload: Any) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _guard_host_origin(self) -> bool:
            host_hdr = self.headers.get("Host") or ""
            if host_hdr:
                h = _host_without_port(host_hdr)
                if h not in allowed_hosts:
                    self._send_json(403, {"error": f"Host not allowed: {h}"})
                    return False
            origin_hdr = self.headers.get("Origin") or ""
            if origin_hdr:
                try:
                    parsed = urllib.parse.urlparse(origin_hdr)
                    origin_host = (parsed.hostname or "").lower()
                except ValueError:
                    origin_host = ""
                if origin_host not in allowed_hosts:
                    self._send_json(403, {"error": "Cross-origin browser request refused"})
                    return False
            return True

        def _require_auth(self, *, admin_only: bool = False) -> TokenEntry | None:
            if not config.tokens:
                self._send_json(503, {"error": "Media Manager tokens are not configured"})
                return None
            entry = _authenticate_token(self.headers.get("Authorization") or "", config.tokens)
            if entry is None:
                self._send_json(401, {"error": "Authentication required"})
                return None
            if admin_only and entry.role != "admin":
                self._send_json(403, {"error": "Admin token required"})
                return None
            return entry

        def _read_json(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length")
            if not length_raw:
                return {}
            try:
                length = int(length_raw)
            except ValueError:
                raise OrchestratorError("Invalid Content-Length", status=400) from None
            if length < 0 or length > MAX_BODY_BYTES:
                raise OrchestratorError("Request body too large", status=413)
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise OrchestratorError("Invalid JSON body", status=400) from None
            if not isinstance(obj, dict):
                raise OrchestratorError("JSON body must be an object", status=400)
            return obj

        def _handle(self, method: str) -> None:
            if not self._guard_host_origin():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                # Public liveness (no secrets, no state mutation)
                if method == "GET" and path == "/v1/health":
                    self._send_json(200, {"ok": True, "service": "spark-media-manager", "version": "4.0.0"})
                    return

                # Routes requiring any valid token (agent or admin)
                if method == "GET" and path == "/v1/models":
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    data = orchestrator.list_models_overview()
                    if entry.role != "admin":
                        # Agents see model statuses & own-needed metadata, not admin controls/bindings.
                        self._send_json(200, {
                            "studio_ok": data["studio_ok"],
                            "studio_error": data["studio_error"],
                            "models": data["models"],
                            "memory": data["memory"],
                            "observed_at": data["observed_at"],
                        })
                        return
                    self._send_json(200, data)
                    return

                if method == "POST" and path == "/v1/jobs":
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    body = self._read_json()
                    model_id = str(body.get("model_id") or body.get("model") or "")
                    tool_name = str(body.get("tool_name") or f"http:{model_id}")
                    params = body.get("params") if isinstance(body.get("params"), dict) else {}
                    explicit_key = body.get("idempotency_key")
                    title = body.get("title") if isinstance(body.get("title"), str) else None
                    dyn_model = self.headers.get("X-Caller-Model") or body.get("caller_model")
                    dyn_endpoint = self.headers.get("X-Caller-Endpoint") or body.get("caller_endpoint")
                    res = orchestrator.submit_job(
                        principal=entry.principal,
                        tool_name=tool_name,
                        model_id=model_id,
                        caller_params=params,
                        explicit_idempotency_key=str(explicit_key) if explicit_key is not None else None,
                        title=title,
                        dynamic_model=str(dyn_model) if dyn_model else None,
                        dynamic_endpoint=str(dyn_endpoint) if dyn_endpoint else None,
                    )
                    self._send_json(200 if res["idempotency"]["deduplicated"] else 201, res)
                    return

                parts = [p for p in path.split("/") if p]

                # GET /v1/jobs
                if method == "GET" and parts == ["v1", "jobs"]:
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    jobs = orchestrator.store.list_jobs(limit=50)
                    if entry.role != "admin":
                        jobs = [j for j in jobs if j["principal"] == entry.principal]
                    self._send_json(200, {"jobs": [orchestrator._format_job_response(j, False) for j in jobs]})
                    return

                # GET /v1/jobs/{id}
                if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "jobs"]:
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    res = orchestrator.get_job(parts[2])
                    self._send_json(200, res)
                    return

                # POST /v1/jobs/{id}/wait
                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "wait":
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    body = self._read_json()
                    timeout_s = body.get("timeout_s")
                    dyn_model = self.headers.get("X-Caller-Model") or body.get("caller_model")
                    dyn_endpoint = self.headers.get("X-Caller-Endpoint") or body.get("caller_endpoint")
                    conn = self.connection
                    res = orchestrator.wait_for_job(
                        parts[2],
                        timeout_s=float(timeout_s) if timeout_s is not None else None,
                        is_disconnected=lambda: _is_socket_closed(conn),
                        principal=entry.principal,
                        dynamic_model=str(dyn_model) if dyn_model else None,
                        dynamic_endpoint=str(dyn_endpoint) if dyn_endpoint else None,
                    )
                    self._send_json(200, res)
                    return

                # POST /v1/jobs/{id}/cancel
                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "cancel":
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    res = orchestrator.cancel_job(parts[2])
                    self._send_json(200, res)
                    return

                # GET /v1/jobs/{id}/artifacts
                if method == "GET" and len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "artifacts":
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    job = orchestrator.get_job(parts[2])
                    self._send_json(200, {"job_id": job["job_id"], "artifacts": job["artifacts"]})
                    return

                # GET /v1/artifacts/{job_id}/{index}
                if method == "GET" and len(parts) == 4 and parts[:2] == ["v1", "artifacts"]:
                    entry = self._require_auth(admin_only=False)
                    if not entry:
                        return
                    try:
                        idx = int(parts[3])
                    except ValueError:
                        raise OrchestratorError("Invalid artifact index", status=400) from None
                    file_path, mime = orchestrator.get_artifact_file(parts[2], idx)
                    size = file_path.stat().st_size
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(size))
                    self.send_header("Content-Disposition", f'inline; filename="{file_path.name}"')
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    with open(file_path, "rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    return

                # ---------- ADMIN-ONLY ROUTES ----------
                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "models"] and parts[3] == "start":
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, orchestrator.start_model(parts[2]))
                    return

                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "models"] and parts[3] == "stop":
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, orchestrator.stop_model(parts[2]))
                    return

                if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "operations"]:
                    if not self._require_auth(admin_only=True):
                        return
                    op = orchestrator.store.get_operation(parts[2])
                    if not op:
                        self._send_json(404, {"error": "Operation not found"})
                        return
                    self._send_json(200, op)
                    return

                if method == "GET" and parts == ["v1", "operations"]:
                    if not self._require_auth(admin_only=True):
                        return
                    limit = int((qs.get("limit") or ["50"])[0])
                    self._send_json(200, {"operations": orchestrator.store.list_operations(limit=limit)})
                    return

                if method == "GET" and parts == ["v1", "deployments"]:
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, {"deployments": orchestrator.list_deployments()})
                    return

                if method == "PUT" and len(parts) == 4 and parts[:2] == ["v1", "deployments"] and parts[3] == "preempt":
                    if not self._require_auth(admin_only=True):
                        return
                    body = self._read_json()
                    allow = bool(body.get("allow_media_preempt"))
                    reason = str(body.get("reason") or "")
                    self._send_json(200, orchestrator.set_preempt_allowed(parts[2], allow, reason))
                    return

                if method == "GET" and parts == ["v1", "caller-bindings"]:
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, {"bindings": orchestrator.store.list_caller_bindings()})
                    return

                if method == "PUT" and len(parts) == 3 and parts[:2] == ["v1", "caller-bindings"]:
                    if not self._require_auth(admin_only=True):
                        return
                    body = self._read_json()
                    dep_id = str(body.get("deployment_id") or "")
                    if not config.deployment_by_id(dep_id):
                        raise OrchestratorError(f"Unknown deployment: {dep_id}", status=404, code="not_found")
                    note = str(body.get("note") or "")
                    res = orchestrator.store.set_caller_binding(parts[2], dep_id, note)
                    orchestrator.store.record_event("info", "caller_binding_updated", f"Bound {parts[2]} -> {dep_id}", {"principal": parts[2], "deployment_id": dep_id})
                    self._send_json(200, res)
                    return

                if method == "GET" and parts == ["v1", "recovery"]:
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, {"recoveries": orchestrator.list_recoveries()})
                    return

                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "recovery"] and parts[3] == "recheck-restore":
                    if not self._require_auth(admin_only=True):
                        return
                    self._send_json(200, orchestrator.recheck_and_restore(parts[2]))
                    return

                if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "recovery"] and parts[3] == "force-restore":
                    entry = self._require_auth(admin_only=True)
                    if not entry:
                        return
                    body = self._read_json()
                    res = orchestrator.force_restore(
                        parts[2],
                        confirmed=body.get("confirmed") is True,
                        ack_risk=body.get("ack_risk") is True,
                        actor=entry.principal,
                    )
                    self._send_json(200, res)
                    return

                if method == "GET" and parts == ["v1", "events"]:
                    if not self._require_auth(admin_only=True):
                        return
                    limit = int((qs.get("limit") or ["100"])[0])
                    self._send_json(200, {"events": orchestrator.store.list_events(limit=limit)})
                    return

                self._send_json(404, {"error": f"Route not found: {method} {path}"})
            except OrchestratorError as exc:
                payload = {"error": str(exc), "code": exc.code, **exc.extra}
                self._send_json(exc.status, payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                try:
                    self._send_json(500, {"error": f"Internal error: {type(exc).__name__}"})
                except OSError:
                    pass

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle("PUT")

    server = ThreadingHTTPServer((config.bind_host, config.bind_port), Handler)
    server.daemon_threads = True
    return server


def run_server(config: ManagerConfig, orchestrator: Orchestrator) -> None:
    # Run 4-condition crash recovery BEFORE accepting any new HTTP requests (§2.2).
    orchestrator.reconcile_on_startup()
    orchestrator.start_background()
    server = create_http_server(config, orchestrator)
    stop_event = threading.Event()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        orchestrator.stop_background()
        server.server_close()
