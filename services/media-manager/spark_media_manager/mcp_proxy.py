"""Stdio MCP proxy forwarding Agent tool calls to Spark Media Manager (pure Python 3 stdlib).

Never talks to Imagination Studio directly; uses a scoped agent token (no admin rights).
Watches stdin EOF so a client disconnect immediately closes any in-flight /wait HTTP socket,
triggering Media Manager's 5-step preempted cleanup when applicable.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "studio_models_status",
        "description": "List Spark Imagination Studio media models, shared module relationships, real availability, loaded state, and memory headroom.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "studio_generate_image",
        "description": (
            "Generate image(s) via Spark Media Manager (flux3k-fast, shared 'comfy' module). "
            "Idempotency: retry = same parameters (or same idempotency_key); regenerate ('another one') = new idempotency_key or new seed. "
            "Returns job_id, seed, idempotency info, and artifacts (when wait=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Image prompt."},
                "preset": {"type": "string", "description": "Studio preset: small, native, p720, sharp."},
                "count": {"type": "integer", "minimum": 1, "maximum": 4},
                "seed": {"type": "integer"},
                "model_id": {"type": "string", "description": "Default: flux3k-fast."},
                "idempotency_key": {"type": "string", "description": "Optional explicit key. Supply a new key to regenerate with identical params."},
                "wait": {"type": "boolean", "description": "Wait until job finishes (default true). Required when caller LLM may be paused."},
                "timeout_s": {"type": "number", "description": "Optional wait limit in seconds."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "studio_generate_video",
        "description": (
            "Generate a video clip via Spark Media Manager (FastH3, shared 'comfy' module). "
            "Idempotency: retry = same parameters (or same idempotency_key); regenerate = new idempotency_key or new seed. "
            "Note: if the caller LLM is paused on this host, this call blocks until media finishes and the LLM is restored."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Video prompt."},
                "preset": {"type": "string", "description": "small (864x480), native (1344x768), p720 (1280x720), sharp (1376x768)."},
                "quality": {"type": "string", "enum": ["fh4", "fh8", "fh20"], "description": "Default: fh8 (fh4 fastest)."},
                "seconds": {"type": "integer", "enum": [5, 8, 10, 15], "description": "Default: 5."},
                "seed": {"type": "integer"},
                "model_id": {"type": "string", "description": "Default: fasth3."},
                "idempotency_key": {"type": "string", "description": "Optional explicit key. Supply a new key to regenerate with identical params."},
                "wait": {"type": "boolean", "description": "Wait until job finishes (default true)."},
                "timeout_s": {"type": "number", "description": "Optional wait limit in seconds."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "studio_generate_voice",
        "description": (
            "Generate speech audio via Fish Audio Drama 3 ('voice' module, lazy-loaded, 300s idle unload). "
            "Idempotency: retry = same parameters (or same idempotency_key); regenerate = new idempotency_key or new seed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Spoken text (up to 6000 chars)."},
                "seed": {"type": "integer"},
                "title": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "wait": {"type": "boolean", "description": "Wait until job finishes (default true)."},
                "timeout_s": {"type": "number"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "studio_generate_music",
        "description": (
            "Optional music generation via YuE2 3B (default) or MiniMax-Music3 ('music' module, lazy-loaded, 300s idle unload). "
            "Idempotency: retry = same parameters (or same idempotency_key); regenerate = new idempotency_key or new seed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caption": {"type": "string", "description": "Style/mood description."},
                "lyrics": {"type": "string", "description": "Optional lyrics."},
                "seconds": {"type": "integer", "minimum": 10, "maximum": 300},
                "engine": {"type": "string", "enum": ["yue2", "music3"]},
                "seed": {"type": "integer"},
                "idempotency_key": {"type": "string"},
                "wait": {"type": "boolean"},
                "timeout_s": {"type": "number"},
            },
            "required": ["caption"],
        },
    },
    {
        "name": "studio_job_status",
        "description": "Query a Media Manager job status, seed, idempotency info, restore status, and artifacts.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "studio_wait_for_jobs",
        "description": "Wait for one or more Media Manager jobs to reach terminal state (and for paused caller LLM restore, if applicable).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10},
                "timeout_s": {"type": "number"},
            },
            "required": ["job_ids"],
        },
    },
    {
        "name": "studio_cancel_job",
        "description": "Cancel a Media Manager job (and trigger safe cleanup/restore if it paused a local LLM).",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "studio_get_artifact",
        "description": "Return artifact metadata and authenticated download paths for a Media Manager job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
]


def load_agent_token() -> str:
    direct = os.environ.get("MEDIA_MANAGER_TOKEN", "").strip()
    if direct:
        return direct
    tfile = os.environ.get("MEDIA_MANAGER_TOKEN_FILE", "").strip()
    if tfile and Path(tfile).is_file():
        return Path(tfile).read_text(encoding="utf-8").strip()
    return ""


class MediaManagerHttpClient:
    def __init__(self, base_url: str, token: str, caller_model: str = "", caller_endpoint: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.caller_model = caller_model
        self.caller_endpoint = caller_endpoint
        self._active_conns: set[http.client.HTTPConnection] = set()
        self._lock = threading.Lock()

    def abort_all(self) -> None:
        """Close active HTTP sockets immediately when MCP client disconnects (stdin EOF)."""
        with self._lock:
            conns = list(self._active_conns)
        for conn in conns:
            try:
                if conn.sock is not None:
                    conn.sock.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def request(self, method: str, path: str, body: dict[str, Any] | None = None, timeout_s: float = 960.0) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=timeout_s)
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.caller_model:
            headers["X-Caller-Model"] = self.caller_model
        if self.caller_endpoint:
            headers["X-Caller-Endpoint"] = self.caller_endpoint
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with self._lock:
            self._active_conns.add(conn)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            parsed_body = json.loads(raw.decode("utf-8")) if raw else {}
            return resp.status, parsed_body if isinstance(parsed_body, dict) else {"data": parsed_body}
        finally:
            with self._lock:
                self._active_conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass


def dispatch_tool(client: MediaManagerHttpClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    def check(status: int, data: dict[str, Any]) -> dict[str, Any]:
        if status >= 400:
            raise RuntimeError(data.get("error") or f"Media Manager returned HTTP {status}")
        return data

    if name == "studio_models_status":
        return check(*client.request("GET", "/v1/models", timeout_s=30.0))

    if name in ("studio_generate_image", "studio_generate_video", "studio_generate_voice", "studio_generate_music"):
        if name == "studio_generate_image":
            model_id = str(args.get("model_id") or "flux3k-fast")
            params = {k: args[k] for k in ("prompt", "preset", "count", "seed") if args.get(k) is not None}
        elif name == "studio_generate_video":
            model_id = str(args.get("model_id") or "fasth3")
            params = {k: args[k] for k in ("prompt", "preset", "quality", "seconds", "seed") if args.get(k) is not None}
        elif name == "studio_generate_voice":
            model_id = "drama-3"
            params = {k: args[k] for k in ("text", "seed") if args.get(k) is not None}
        else:
            eng = str(args.get("engine") or "yue2")
            model_id = "music3" if eng == "music3" else "yue2-3b"
            params = {k: args[k] for k in ("caption", "lyrics", "seconds", "seed", "engine") if args.get(k) is not None}

        body: dict[str, Any] = {"tool_name": name, "model_id": model_id, "params": params}
        if args.get("idempotency_key"):
            body["idempotency_key"] = str(args["idempotency_key"])
        if args.get("title"):
            body["title"] = str(args["title"])
        submitted = check(*client.request("POST", "/v1/jobs", body, timeout_s=180.0))
        if args.get("wait", True) and submitted.get("status") not in ("done", "failed", "cancelled", "rejected"):
            wait_body: dict[str, Any] = {}
            if args.get("timeout_s") is not None:
                wait_body["timeout_s"] = float(args["timeout_s"])
            wait_http_timeout = float(args.get("timeout_s") or 900.0) + 120.0
            waited = check(*client.request("POST", f"/v1/jobs/{submitted['job_id']}/wait", wait_body, timeout_s=wait_http_timeout))
            return waited
        return submitted

    if name == "studio_job_status":
        jid = urllib.parse.quote(str(args["job_id"]), safe="")
        return check(*client.request("GET", f"/v1/jobs/{jid}", timeout_s=30.0))

    if name == "studio_wait_for_jobs":
        ids = args.get("job_ids") or []
        if not isinstance(ids, list) or not ids:
            raise ValueError("job_ids must be a non-empty list")
        wait_body = {"timeout_s": float(args["timeout_s"])} if args.get("timeout_s") is not None else {}
        timeout_http = float(args.get("timeout_s") or 900.0) + 120.0
        results = []
        for raw_id in ids[:10]:
            jid = urllib.parse.quote(str(raw_id), safe="")
            results.append(check(*client.request("POST", f"/v1/jobs/{jid}/wait", wait_body, timeout_s=timeout_http)))
        return {"jobs": results}

    if name == "studio_cancel_job":
        jid = urllib.parse.quote(str(args["job_id"]), safe="")
        return check(*client.request("POST", f"/v1/jobs/{jid}/cancel", {}, timeout_s=120.0))

    if name == "studio_get_artifact":
        jid = urllib.parse.quote(str(args["job_id"]), safe="")
        return check(*client.request("GET", f"/v1/jobs/{jid}/artifacts", timeout_s=30.0))

    raise ValueError(f"Unknown tool: {name}")


def handle_rpc(client: MediaManagerHttpClient, message: dict[str, Any]) -> dict[str, Any]:
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "spark-media-manager", "version": "4.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            out = dispatch_tool(client, str(params.get("name") or ""), params.get("arguments") or {})
            return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}]}
        except Exception as exc:  # noqa: BLE001
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    raise LookupError(f"method not found: {method}")


def run_mcp_stdio(
    *,
    base_url: str | None = None,
    token: str | None = None,
    stdin=None,
    stdout=None,
    abort_on_eof: bool = True,
) -> None:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    url = base_url or os.environ.get("MEDIA_MANAGER_URL") or "http://127.0.0.1:7880"
    tok = token if token is not None else load_agent_token()
    caller_model = os.environ.get("MEDIA_MANAGER_CALLER_MODEL", "").strip()
    caller_endpoint = os.environ.get("MEDIA_MANAGER_CALLER_ENDPOINT", "").strip()
    client = MediaManagerHttpClient(url, tok, caller_model=caller_model, caller_endpoint=caller_endpoint)
    out_lock = threading.Lock()
    eof_event = threading.Event()

    def write_reply(reply: dict[str, Any]) -> None:
        with out_lock:
            out_stream.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out_stream.flush()

    def worker(msg: dict[str, Any]) -> None:
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
        try:
            reply["result"] = handle_rpc(client, msg)
        except LookupError as exc:
            reply["error"] = {"code": -32601, "message": str(exc)}
        if not eof_event.is_set():
            try:
                write_reply(reply)
            except OSError:
                eof_event.set()
                client.abort_all()

    threads: list[threading.Thread] = []
    for line in in_stream:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue
        t = threading.Thread(target=worker, args=(msg,), daemon=True)
        threads.append(t)
        t.start()

    if abort_on_eof:
        # Real stdio MCP sessions keep stdin open until the client disconnects or exits;
        # abort any in-flight /wait HTTP sockets immediately so Media Manager runs §3.2 cleanup.
        eof_event.set()
        client.abort_all()
        for t in threads:
            t.join(timeout=0.5)
    else:
        for t in threads:
            t.join(timeout=5.0)
        eof_event.set()
        client.abort_all()
