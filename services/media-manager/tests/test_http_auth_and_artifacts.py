"""Tests for HTTP auth, role separation, Host/Origin guards, artifact path traversal, and MCP proxy."""
from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path

from spark_media_manager.http_server import create_http_server
from spark_media_manager.mcp_proxy import run_mcp_stdio
from spark_media_manager.orchestrator import Orchestrator
from spark_media_manager.store import StateStore

from .helpers import FakeLlmAdapter, FakeStudio, make_test_config


class HttpAuthAndMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_test_config(Path(self.tmp.name), admin_token="adm-secret", agent_token="agt-secret")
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
        self.server = create_http_server(self.cfg, self.orch)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body=None, token: str | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = dict(headers or {})
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, raw

    def test_auth_roles_and_origin_host_guards(self) -> None:
        st, _ = self._req("GET", "/v1/health")
        self.assertEqual(st, 200)

        st, _ = self._req("GET", "/v1/models")
        self.assertEqual(st, 401)

        # Cross-origin browser request refused even on loopback
        st, _ = self._req("GET", "/v1/models", token="adm-secret", headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)

        # Bad Host header (DNS rebinding) refused
        st, _ = self._req("GET", "/v1/models", token="adm-secret", headers={"Host": "attacker.example"})
        self.assertEqual(st, 403)

        # Agent token can list models, CANNOT invoke admin stop route
        st, _ = self._req("GET", "/v1/models", token="agt-secret")
        self.assertEqual(st, 200)
        st, _ = self._req("POST", "/v1/models/flux3k-fast/stop", body={}, token="agt-secret")
        self.assertEqual(st, 403)

        # Admin token succeeds
        st, _ = self._req("POST", "/v1/models/flux3k-fast/start", body={}, token="adm-secret")
        self.assertEqual(st, 200)

    def test_artifact_download_and_traversal_blocked(self) -> None:
        st, raw = self._req(
            "POST",
            "/v1/jobs",
            body={"tool_name": "studio_generate_image", "model_id": "flux3k-fast", "params": {"prompt": "cat"}},
            token="agt-secret",
        )
        self.assertEqual(st, 201)
        job = json.loads(raw)
        img = Path(self.cfg.studio_home) / "scouts" / "pic.png"
        img.parent.mkdir(parents=True, exist_ok=True)
        img.write_bytes(b"PNGDATA")
        self.studio.jobs[job["studio_job_id"]].update(status="done", outputs=["scouts/pic.png"])

        st, data = self._req("GET", f"/v1/artifacts/{job['job_id']}/0", token="agt-secret")
        self.assertEqual(st, 200)
        self.assertEqual(data, b"PNGDATA")

        # Inject traversal path into stored job and confirm blocked
        self.store.update_job(job["job_id"], artifacts=[{"index": 0, "path": "../../etc/passwd", "mime": "text/plain"}])
        st, _ = self._req("GET", f"/v1/artifacts/{job['job_id']}/0", token="agt-secret")
        self.assertIn(st, (400, 403))

    def test_mcp_stdio_roundtrip(self) -> None:
        requests = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "studio_models_status", "arguments": {}}}),
        ]) + "\n"
        out_buf = io.StringIO()
        run_mcp_stdio(base_url=f"http://127.0.0.1:{self.port}", token="agt-secret", stdin=io.StringIO(requests), stdout=out_buf, abort_on_eof=False)
        replies = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        by_id = {r["id"]: r for r in replies}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "spark-media-manager")
        names = [t["name"] for t in by_id[2]["result"]["tools"]]
        self.assertIn("studio_generate_video", names)
        self.assertIn("studio_generate_voice", names)
        self.assertFalse(by_id[3]["result"].get("isError"))


if __name__ == "__main__":
    unittest.main()
