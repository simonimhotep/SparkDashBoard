"""CLI entrypoint for Spark Media Manager (serve | mcp | init-tokens | status)."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.request
from pathlib import Path

from .config import hash_token, load_config
from .http_server import run_server
from .mcp_proxy import run_mcp_stdio
from .orchestrator import Orchestrator
from .store import StateStore
from .studio_adapter import StudioAdapter


def cmd_init_tokens(args: argparse.Namespace) -> int:
    out_dir = Path(args.dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    principals = [
        ("sparkdash-admin", "admin", "admin.token"),
        ("dsh", "agent", "agent-dsh.token"),
        ("claude-code", "agent", "agent-claude.token"),
        ("cli", "agent", "agent-cli.token"),
    ]
    hashes = []
    for principal, role, filename in principals:
        tok_path = out_dir / filename
        if tok_path.is_file() and not args.rotate:
            tok = tok_path.read_text(encoding="utf-8").strip()
        else:
            tok = secrets.token_urlsafe(32)
            fd = os.open(tok_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
        hashes.append({"principal": principal, "role": role, "sha256": hash_token(tok)})
    tokens_json = out_dir / "tokens.json"
    fd = os.open(tokens_json, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"tokens": hashes}, fh, indent=2)
        fh.write("\n")
    print(f"Initialized {len(hashes)} token(s) in {out_dir} (hashes written to tokens.json; raw values not printed).")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_db)
    studio = StudioAdapter(cfg)
    orchestrator = Orchestrator(cfg, store, studio)
    run_server(cfg, orchestrator)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    run_mcp_stdio(base_url=args.url)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    url = args.url.rstrip("/") + "/v1/health"
    with urllib.request.urlopen(url, timeout=5) as resp:
        print(resp.read().decode("utf-8"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spark-media-manager")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the Media Manager HTTP server")
    p_serve.add_argument("--config", required=True, help="Path to config.json")
    p_serve.set_defaults(func=cmd_serve)

    p_mcp = sub.add_parser("mcp", help="Run stdio MCP proxy")
    p_mcp.add_argument("--url", default=os.environ.get("MEDIA_MANAGER_URL", "http://127.0.0.1:7880"))
    p_mcp.set_defaults(func=cmd_mcp)

    p_tok = sub.add_parser("init-tokens", help="Generate scoped tokens and SHA-256 hash manifest")
    p_tok.add_argument("--dir", required=True)
    p_tok.add_argument("--rotate", action="store_true")
    p_tok.set_defaults(func=cmd_init_tokens)

    p_status = sub.add_parser("status", help="Check /v1/health")
    p_status.add_argument("--url", default="http://127.0.0.1:7880")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
