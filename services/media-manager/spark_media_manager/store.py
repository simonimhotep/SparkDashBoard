"""SQLite WAL persistence for operations, jobs, idempotency, caller bindings, and sanitized events."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ACTIVE_JOB_STATES = ("submitting", "queued", "accepted", "loading", "running", "cancelling")
TERMINAL_JOB_STATES = ("done", "failed", "cancelled", "rejected")
SENSITIVE_KEYS = frozenset({"prompt", "text", "lyrics", "caption", "instruction", "token", "authorization", "api_key", "secret", "password"})


def now_ts() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}-{time.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def derive_idempotency_key(principal: str, tool_name: str, caller_params: dict[str, Any]) -> str:
    """Deterministic key computed strictly BEFORE server generates any random seed."""
    payload = canonical_json({"principal": principal, "tool": tool_name, "params": caller_params})
    return "param:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def sanitize_mapping(data: dict[str, Any] | None) -> dict[str, Any]:
    """Strip prompts, audio text, lyrics, tokens, and secrets before persisting logs or events."""
    if not data:
        return {}
    out: dict[str, Any] = {}
    for k, v in data.items():
        lk = str(k).lower()
        if lk in SENSITIVE_KEYS or any(s in lk for s in ("token", "secret", "password", "auth_header")):
            out[k] = "<redacted>"
        elif isinstance(v, dict):
            out[k] = sanitize_mapping(v)
        elif isinstance(v, list):
            out[k] = [sanitize_mapping(i) if isinstance(i, dict) else i for i in v[:50]]
        elif isinstance(v, str) and len(v) > 300:
            out[k] = v[:300] + "…"
        else:
            out[k] = v
    return out


class StateStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT PRIMARY KEY,
                op_type TEXT NOT NULL,
                target TEXT NOT NULL,
                job_id TEXT,
                studio_job_id TEXT,
                idempotency_key TEXT,
                state TEXT NOT NULL,
                pause_before_state TEXT,
                paused_at REAL,
                owned_by_service INTEGER NOT NULL DEFAULT 0,
                desired_restore_state TEXT,
                deployment_identity_json TEXT,
                steps_json TEXT NOT NULL DEFAULT '[]',
                reason TEXT,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                idempotency_key TEXT UNIQUE NOT NULL,
                idempotency_key_source TEXT NOT NULL,
                principal TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                model_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                params_digest TEXT NOT NULL,
                seed INTEGER,
                studio_job_id TEXT,
                submit_attempted INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                cancel_source TEXT,
                preempted_deployment TEXT,
                pause_operation_id TEXT,
                caller_llm_unconfirmed INTEGER NOT NULL DEFAULT 0,
                restore_status TEXT,
                artifacts_json TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS caller_bindings (
                principal TEXT PRIMARY KEY,
                deployment_id TEXT NOT NULL,
                updated_at REAL NOT NULL,
                note TEXT
            );

            CREATE TABLE IF NOT EXISTS deployment_settings (
                deployment_id TEXT PRIMARY KEY,
                allow_media_preempt INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                reason TEXT
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- events ----------

    def record_event(self, level: str, kind: str, message: str, meta: dict[str, Any] | None = None) -> None:
        safe = canonical_json(sanitize_mapping(meta))
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (level, kind, message, meta_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (level, kind, str(message)[:500], safe, now_ts()),
            )
            self._conn.commit()

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, level, kind, message, meta_json, created_at FROM events ORDER BY event_id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "level": r["level"],
                "kind": r["kind"],
                "message": r["message"],
                "meta": json.loads(r["meta_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ---------- operations ----------

    def _row_to_op(self, r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        return {
            "operation_id": r["operation_id"],
            "op_type": r["op_type"],
            "target": r["target"],
            "job_id": r["job_id"],
            "studio_job_id": r["studio_job_id"],
            "idempotency_key": r["idempotency_key"],
            "state": r["state"],
            "pause_before_state": r["pause_before_state"],
            "paused_at": r["paused_at"],
            "owned_by_service": bool(r["owned_by_service"]),
            "desired_restore_state": r["desired_restore_state"],
            "deployment_identity": json.loads(r["deployment_identity_json"]) if r["deployment_identity_json"] else None,
            "steps": json.loads(r["steps_json"]),
            "reason": r["reason"],
            "error": r["error"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "finished_at": r["finished_at"],
        }

    def create_operation(
        self,
        op_type: str,
        target: str,
        *,
        job_id: str | None = None,
        studio_job_id: str | None = None,
        idempotency_key: str | None = None,
        state: str = "running",
        pause_before_state: str | None = None,
        paused_at: float | None = None,
        owned_by_service: bool = False,
        desired_restore_state: str | None = None,
        deployment_identity: dict[str, Any] | None = None,
        reason: str | None = None,
        step: str | None = None,
    ) -> dict[str, Any]:
        op_id = new_id("op")
        ts = now_ts()
        steps_init = [{"at": ts, "step": str(step)[:300]}] if step else []
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO operations (
                    operation_id, op_type, target, job_id, studio_job_id, idempotency_key,
                    state, pause_before_state, paused_at, owned_by_service, desired_restore_state,
                    deployment_identity_json, steps_json, reason, error, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)
                """,
                (
                    op_id, op_type, target, job_id, studio_job_id, idempotency_key,
                    state, pause_before_state, paused_at, 1 if owned_by_service else 0, desired_restore_state,
                    canonical_json(deployment_identity) if deployment_identity is not None else None,
                    canonical_json(steps_init),
                    reason, ts, ts,
                ),
            )
            self._conn.commit()
            return self.get_operation(op_id)  # type: ignore[return-value]

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
        return self._row_to_op(row)

    def update_operation(
        self,
        operation_id: str,
        *,
        state: str | None = None,
        job_id: str | None = None,
        studio_job_id: str | None = None,
        pause_before_state: str | None = None,
        paused_at: float | None = None,
        owned_by_service: bool | None = None,
        desired_restore_state: str | None = None,
        deployment_identity: dict[str, Any] | None = None,
        reason: str | None = None,
        error: str | None = None,
        step: str | None = None,
        finished: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            cur = self.get_operation(operation_id)
            if cur is None:
                raise KeyError(f"unknown operation: {operation_id}")
            steps = list(cur["steps"])
            if step:
                steps.append({"at": now_ts(), "step": str(step)[:300]})
            ts = now_ts()
            self._conn.execute(
                """
                UPDATE operations SET
                    state = ?, job_id = ?, studio_job_id = ?, pause_before_state = ?,
                    paused_at = ?, owned_by_service = ?, desired_restore_state = ?,
                    deployment_identity_json = ?, steps_json = ?, reason = ?, error = ?,
                    updated_at = ?, finished_at = ?
                WHERE operation_id = ?
                """,
                (
                    state if state is not None else cur["state"],
                    job_id if job_id is not None else cur["job_id"],
                    studio_job_id if studio_job_id is not None else cur["studio_job_id"],
                    pause_before_state if pause_before_state is not None else cur["pause_before_state"],
                    paused_at if paused_at is not None else cur["paused_at"],
                    1 if (owned_by_service if owned_by_service is not None else cur["owned_by_service"]) else 0,
                    desired_restore_state if desired_restore_state is not None else cur["desired_restore_state"],
                    canonical_json(deployment_identity) if deployment_identity is not None else (
                        canonical_json(cur["deployment_identity"]) if cur["deployment_identity"] is not None else None
                    ),
                    canonical_json(steps),
                    reason if reason is not None else cur["reason"],
                    error if error is not None else cur["error"],
                    ts,
                    ts if finished else cur["finished_at"],
                    operation_id,
                ),
            )
            self._conn.commit()
            return self.get_operation(operation_id)  # type: ignore[return-value]

    def list_open_pause_operations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM operations
                WHERE op_type = 'preempt'
                  AND owned_by_service = 1
                  AND state IN ('pausing', 'paused', 'release_unconfirmed', 'restore_failed', 'restoring', 'unknown')
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [self._row_to_op(r) for r in rows if r is not None]  # type: ignore[misc]

    def active_paused_deployments(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for op in self.list_open_pause_operations():
            if op["state"] in ("pausing", "paused", "release_unconfirmed", "restore_failed", "restoring"):
                result[op["target"]] = op
        return result

    def list_operations(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM operations ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
        return [self._row_to_op(r) for r in rows if r is not None]  # type: ignore[misc]

    # ---------- jobs & idempotency ----------

    def _row_to_job(self, r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        return {
            "job_id": r["job_id"],
            "idempotency_key": r["idempotency_key"],
            "idempotency_key_source": r["idempotency_key_source"],
            "principal": r["principal"],
            "tool_name": r["tool_name"],
            "model_id": r["model_id"],
            "kind": r["kind"],
            "params_digest": r["params_digest"],
            "seed": r["seed"],
            "studio_job_id": r["studio_job_id"],
            "submit_attempted": bool(r["submit_attempted"]),
            "status": r["status"],
            "cancel_source": r["cancel_source"],
            "preempted_deployment": r["preempted_deployment"],
            "pause_operation_id": r["pause_operation_id"],
            "caller_llm_unconfirmed": bool(r["caller_llm_unconfirmed"]),
            "restore_status": r["restore_status"],
            "artifacts": json.loads(r["artifacts_json"]),
            "error": r["error"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "finished_at": r["finished_at"],
        }

    def find_valid_idempotent_job(self, idempotency_key: str, ttl_s: float) -> dict[str, Any] | None:
        """Keys never expire while the job is still active (queued/running/etc.)."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            job = self._row_to_job(row)
            if job is None:
                return None
            if job["status"] in ACTIVE_JOB_STATES:
                return job
            age = now_ts() - (job["finished_at"] or job["created_at"])
            if age <= ttl_s:
                return job
            # Expired terminal key: rename old key to preserve history without colliding with the new request.
            archived_key = f"{idempotency_key}:expired:{int(now_ts())}:{uuid.uuid4().hex[:6]}"
            self._conn.execute("UPDATE jobs SET idempotency_key = ? WHERE job_id = ?", (archived_key, job["job_id"]))
            self._conn.commit()
            return None

    def create_job_with_idempotency(
        self,
        *,
        idempotency_key: str,
        idempotency_key_source: str,
        principal: str,
        tool_name: str,
        model_id: str,
        kind: str,
        params_digest: str,
        seed: int | None,
        ttl_s: float,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically create a job or return the existing deduplicated job. Returns (job, deduplicated)."""
        with self._lock:
            existing = self.find_valid_idempotent_job(idempotency_key, ttl_s)
            if existing is not None:
                return existing, True
            job_id = new_id("job")
            ts = now_ts()
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, idempotency_key, idempotency_key_source, principal, tool_name, model_id,
                    kind, params_digest, seed, studio_job_id, submit_attempted, status,
                    cancel_source, preempted_deployment, pause_operation_id, caller_llm_unconfirmed,
                    restore_status, artifacts_json, error, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 'queued', NULL, NULL, NULL, 0, NULL, '[]', NULL, ?, ?, NULL)
                """,
                (job_id, idempotency_key, idempotency_key_source, principal, tool_name, model_id, kind, params_digest, seed, ts, ts),
            )
            self._conn.commit()
            return self.get_job(job_id), False  # type: ignore[return-value]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        studio_job_id: str | None = None,
        submit_attempted: bool | None = None,
        cancel_source: str | None = None,
        preempted_deployment: str | None = None,
        pause_operation_id: str | None = None,
        caller_llm_unconfirmed: bool | None = None,
        restore_status: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        error: str | None = None,
        finished: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            cur = self.get_job(job_id)
            if cur is None:
                raise KeyError(f"unknown job: {job_id}")
            ts = now_ts()
            self._conn.execute(
                """
                UPDATE jobs SET
                    status = ?, studio_job_id = ?, submit_attempted = ?, cancel_source = ?,
                    preempted_deployment = ?, pause_operation_id = ?, caller_llm_unconfirmed = ?,
                    restore_status = ?, artifacts_json = ?, error = ?, updated_at = ?, finished_at = ?
                WHERE job_id = ?
                """,
                (
                    status if status is not None else cur["status"],
                    studio_job_id if studio_job_id is not None else cur["studio_job_id"],
                    1 if (submit_attempted if submit_attempted is not None else cur["submit_attempted"]) else 0,
                    cancel_source if cancel_source is not None else cur["cancel_source"],
                    preempted_deployment if preempted_deployment is not None else cur["preempted_deployment"],
                    pause_operation_id if pause_operation_id is not None else cur["pause_operation_id"],
                    1 if (caller_llm_unconfirmed if caller_llm_unconfirmed is not None else cur["caller_llm_unconfirmed"]) else 0,
                    restore_status if restore_status is not None else cur["restore_status"],
                    canonical_json(artifacts) if artifacts is not None else canonical_json(cur["artifacts"]),
                    error if error is not None else cur["error"],
                    ts,
                    ts if finished else cur["finished_at"],
                    job_id,
                ),
            )
            self._conn.commit()
            return self.get_job(job_id)  # type: ignore[return-value]

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
        return [self._row_to_job(r) for r in rows if r is not None]  # type: ignore[misc]

    # ---------- caller bindings & deployment settings ----------

    def set_caller_binding(self, principal: str, deployment_id: str, note: str = "") -> dict[str, Any]:
        ts = now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO caller_bindings (principal, deployment_id, updated_at, note)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(principal) DO UPDATE SET
                    deployment_id = excluded.deployment_id,
                    updated_at = excluded.updated_at,
                    note = excluded.note
                """,
                (principal, deployment_id, ts, note[:200]),
            )
            self._conn.commit()
        return {"principal": principal, "deployment_id": deployment_id, "updated_at": ts, "note": note[:200]}

    def get_caller_binding(self, principal: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM caller_bindings WHERE principal = ?", (principal,)).fetchone()
        if row is None:
            return None
        return {"principal": row["principal"], "deployment_id": row["deployment_id"], "updated_at": row["updated_at"], "note": row["note"]}

    def list_caller_bindings(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM caller_bindings ORDER BY principal ASC").fetchall()
        return [{"principal": r["principal"], "deployment_id": r["deployment_id"], "updated_at": r["updated_at"], "note": r["note"]} for r in rows]

    def set_deployment_preempt(self, deployment_id: str, allow: bool, reason: str = "") -> dict[str, Any]:
        ts = now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO deployment_settings (deployment_id, allow_media_preempt, updated_at, reason)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(deployment_id) DO UPDATE SET
                    allow_media_preempt = excluded.allow_media_preempt,
                    updated_at = excluded.updated_at,
                    reason = excluded.reason
                """,
                (deployment_id, 1 if allow else 0, ts, reason[:200]),
            )
            self._conn.commit()
        return {"deployment_id": deployment_id, "allow_media_preempt": bool(allow), "updated_at": ts, "reason": reason[:200]}

    def get_deployment_preempt(self, deployment_id: str, default: bool = False) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT allow_media_preempt FROM deployment_settings WHERE deployment_id = ?",
                (deployment_id,),
            ).fetchone()
        if row is None:
            return default
        return bool(row["allow_media_preempt"])
