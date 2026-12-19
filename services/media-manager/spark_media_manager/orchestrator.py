"""Core orchestration state machine implementing all finalized v4.0 safety rules."""
from __future__ import annotations

import hashlib
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import ManagerConfig
from .llm_adapter import LlmAdapter, build_adapter
from .store import ACTIVE_JOB_STATES, StateStore, TERMINAL_JOB_STATES, canonical_json, derive_idempotency_key
from .studio_adapter import StudioAdapter, StudioError, read_proc_meminfo_mb


class OrchestratorError(RuntimeError):
    def __init__(self, message: str, status: int = 400, code: str = "error", extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra or {}


class Orchestrator:
    def __init__(
        self,
        config: ManagerConfig,
        store: StateStore,
        studio: StudioAdapter,
        adapters: dict[str, LlmAdapter] | None = None,
        meminfo_fn: Callable[[], dict[str, int]] = read_proc_meminfo_mb,
    ) -> None:
        self.config = config
        self.store = store
        self.studio = studio
        self._meminfo_fn = meminfo_fn
        self._host_lock = threading.RLock()
        self._idempotency_lock = threading.Lock()
        self._cancel_requested: set[str] = set()
        self._stop_bg = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self.logs_dir = Path(config.state_dir) / "logs"

        if adapters is not None:
            self.adapters = adapters
        else:
            self.adapters = {
                d["deployment_id"]: build_adapter(d)
                for d in config.llm_deployments
                if d.get("enabled", True)
            }

    # ---------- background periodic recheck ----------

    def start_background(self) -> None:
        if self._bg_thread is not None and self._bg_thread.is_alive():
            return
        self._stop_bg.clear()
        self._bg_thread = threading.Thread(target=self._recheck_loop, name="media-manager-recheck", daemon=True)
        self._bg_thread.start()

    def stop_background(self) -> None:
        self._stop_bg.set()
        if self._bg_thread is not None:
            self._bg_thread.join(timeout=2.0)

    def _recheck_loop(self) -> None:
        interval = max(1.0, float(self.config.thresholds.get("recheck_interval_s", 30)))
        while not self._stop_bg.wait(interval):
            try:
                self.periodic_recheck_once()
            except Exception as exc:  # noqa: BLE001 - background thread must keep alive
                self.store.record_event("error", "recheck_error", f"Periodic recheck error: {exc}")

    # ---------- deployment policy & caller LLM resolution ----------

    def is_preempt_allowed(self, deployment_id: str) -> bool:
        dep = self.config.deployment_by_id(deployment_id)
        if not dep or not dep.get("enabled", True) or dep.get("kind") == "external-readonly":
            return False
        default = bool(dep.get("allow_media_preempt", False))
        return self.store.get_deployment_preempt(deployment_id, default=default)

    def set_preempt_allowed(self, deployment_id: str, allow: bool, reason: str = "") -> dict[str, Any]:
        dep = self.config.deployment_by_id(deployment_id)
        if not dep:
            raise OrchestratorError(f"Unknown deployment: {deployment_id}", status=404, code="not_found")
        if dep.get("kind") == "external-readonly" and allow:
            raise OrchestratorError("External read-only deployment cannot enable media preemption.", status=400, code="invalid_policy")
        if not dep.get("enabled", True) and allow:
            raise OrchestratorError("Disabled deployment cannot enable media preemption.", status=400, code="disabled")
        res = self.store.set_deployment_preempt(deployment_id, allow, reason)
        self.store.record_event("info", "policy_change", f"allow_media_preempt={allow} for {deployment_id}", {"deployment_id": deployment_id, "allow": allow, "reason": reason})
        return res

    def resolve_caller_deployment(
        self,
        principal: str,
        *,
        dynamic_model: str | None = None,
        dynamic_endpoint: str | None = None,
    ) -> dict[str, Any]:
        """Resolve caller LLM deployment per REVIEW-v4 §3.1.

        Dynamic headers take strict precedence; if dynamic resolves to an external or unregistered
        model, do NOT fall back to a potentially stale static mapping.
        """
        raw_dynamic = (dynamic_model or "").strip() or (dynamic_endpoint or "").strip()
        if raw_dynamic:
            matched = self.config.resolve_deployment_by_model(raw_dynamic)
            if matched:
                dep = self.config.deployment_by_id(matched)
                return {
                    "status": "confirmed",
                    "source": "dynamic_header",
                    "deployment_id": matched,
                    "is_external": bool(dep and dep.get("kind") == "external-readonly"),
                }
            # Explicit dynamic identifier that does not map to any local managed deployment ->
            # external / unregistered; do NOT fall back to stale static binding.
            return {
                "status": "confirmed_external",
                "source": "dynamic_header",
                "deployment_id": None,
                "is_external": True,
                "raw_model": raw_dynamic,
            }

        binding = self.store.get_caller_binding(principal)
        if binding:
            dep_id = binding["deployment_id"]
            dep = self.config.deployment_by_id(dep_id)
            if dep:
                return {
                    "status": "confirmed",
                    "source": "static_binding",
                    "deployment_id": dep_id,
                    "is_external": dep.get("kind") == "external-readonly",
                }
            self.store.record_event(
                "warn",
                "caller_binding_invalid",
                f"Static caller binding for {principal} points to unknown deployment {dep_id}",
                {"principal": principal, "deployment_id": dep_id},
            )
        return {
            "status": "unconfirmed",
            "source": "missing",
            "deployment_id": None,
            "is_external": False,
        }

    # ---------- startup crash recovery (4 hard conditions, §2.2) ----------

    def reconcile_on_startup(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        with self._host_lock:
            open_ops = self.store.list_open_pause_operations()
            for op in open_ops:
                results.append(self._reconcile_pause_op(op, trigger="startup_crash_recovery"))
        return results

    def _reconcile_pause_op(self, op: dict[str, Any], *, trigger: str) -> dict[str, Any]:
        op_id = op["operation_id"]
        dep_id = op["target"]
        adapter = self.adapters.get(dep_id)
        if adapter is None:
            updated = self.store.update_operation(op_id, state="unknown", error=f"No adapter for {dep_id}", step=f"{trigger}: unknown adapter")
            self.store.record_event("error", "recovery_unknown", f"No adapter for {dep_id}", {"operation_id": op_id})
            return updated

        # Condition 1: record completeness
        required = (op.get("deployment_identity"), op.get("pause_before_state"), op.get("desired_restore_state"))
        if not all(required) or not op.get("owned_by_service"):
            updated = self.store.update_operation(op_id, state="unknown", error="Incomplete pause record; refusing auto-restore.", step=f"{trigger}: incomplete record")
            self.store.record_event("warn", "recovery_unknown", f"Incomplete pause record for {op_id}", {"operation_id": op_id, "deployment_id": dep_id})
            return updated

        # Check current deployment state first
        cur = adapter.inspect()
        if cur["state"] == "running":
            # Externally started during crash/outage -> NEVER stop, NEVER double-start; close record & alert!
            updated = self.store.update_operation(
                op_id,
                state="closed_external_start",
                reason="Deployment was already running (started externally).",
                step=f"{trigger}: deployment already running externally, closing record",
                finished=True,
            )
            self.store.record_event("warn", "recovery_external_start", f"{dep_id} already running; closed {op_id} without touching it", {"operation_id": op_id, "deployment_id": dep_id})
            return updated

        # Condition 2 & 3: still stopped (paused state) AND verifiable identity matches
        if cur["state"] != "stopped":
            updated = self.store.update_operation(op_id, state="unknown", error=f"Unexpected state '{cur['state']}'; refusing auto-restore.", step=f"{trigger}: unexpected state {cur['state']}")
            self.store.record_event("warn", "recovery_unknown", f"Unexpected state for {dep_id}: {cur['state']}", {"operation_id": op_id})
            return updated
        if not adapter.identity_matches(op.get("deployment_identity")):
            updated = self.store.update_operation(op_id, state="unknown", error="Deployment identity changed since pause; refusing auto-restore.", step=f"{trigger}: identity mismatch")
            self.store.record_event("error", "recovery_identity_mismatch", f"Identity changed for {dep_id}; refusing restore", {"operation_id": op_id})
            return updated

        # Condition 4: Studio reconciliation — NO non-terminal media jobs AND modules released!
        job = self.store.get_job(op["job_id"]) if op.get("job_id") else None
        cleanup = self._run_five_step_cleanup(op, job, trigger=trigger, skip_restore=False)
        return cleanup

    # ---------- model management ----------

    def list_models_overview(self) -> dict[str, Any]:
        probe = self.studio.probe_models()
        deployments = self.list_deployments()
        recoveries = self.list_recoveries()
        return {
            **probe,
            "thresholds": {
                "floor_mb": self.config.thresholds["floor_mb"],
                "warn_mb": self.config.thresholds["warn_mb"],
                "max_pause_s": self.config.thresholds["max_pause_s"],
            },
            "deployments": deployments,
            "caller_bindings": self.store.list_caller_bindings(),
            "recoveries": recoveries,
            "events": self.store.list_events(limit=30),
        }

    def list_deployments(self) -> list[dict[str, Any]]:
        paused_map = self.store.active_paused_deployments()
        out: list[dict[str, Any]] = []
        for dep in self.config.llm_deployments:
            dep_id = dep["deployment_id"]
            adapter = self.adapters.get(dep_id)
            snap = adapter.inspect() if adapter else {"state": "disabled", "healthy": False, "in_flight": None, "can_stop_safely": False}
            out.append(
                {
                    "deployment_id": dep_id,
                    "display_name": dep.get("display_name") or dep_id,
                    "kind": dep.get("kind"),
                    "host": dep.get("host"),
                    "port": dep.get("port"),
                    "endpoint": dep.get("endpoint"),
                    "enabled": bool(dep.get("enabled", True)),
                    "disabled_reason": dep.get("disabled_reason"),
                    "allow_media_preempt": self.is_preempt_allowed(dep_id),
                    "state": snap.get("state"),
                    "healthy": snap.get("healthy"),
                    "in_flight": snap.get("in_flight"),
                    "can_stop_safely": snap.get("can_stop_safely"),
                    "paused_by_service": dep_id in paused_map,
                    "pause_operation_id": paused_map[dep_id]["operation_id"] if dep_id in paused_map else None,
                    "reason": snap.get("reason"),
                    "direct_client_notice": "Pausing this LLM temporarily disconnects clients connected directly to it.",
                }
            )
        return out

    def start_model(self, model_id: str) -> dict[str, Any]:
        model = self.config.model_by_id(model_id)
        if not model:
            raise OrchestratorError(f"Unknown model: {model_id}", status=404, code="not_found")
        if not self._host_lock.acquire(blocking=False):
            raise OrchestratorError("Another resource mutation is in progress on this host.", status=409, code="host_busy")
        try:
            op = self.store.create_operation("start", model_id, step=f"starting module {model['module']}")
            try:
                res = self.studio.start_module(model["module"])
                op = self.store.update_operation(op["operation_id"], state="completed", reason=res.get("note"), step=f"result: {res.get('state')}", finished=True)
                self.store.record_event("info", "model_start", f"Start requested for {model_id} (module {model['module']})", {"operation_id": op["operation_id"], "state": res.get("state")})
                return {**op, "result": res}
            except StudioError as exc:
                op = self.store.update_operation(op["operation_id"], state="failed", error=str(exc), step=f"failed: {exc}", finished=True)
                raise OrchestratorError(str(exc), status=502, code="studio_error", extra={"operation": op}) from None
        finally:
            self._host_lock.release()

    def stop_model(self, model_id: str) -> dict[str, Any]:
        model = self.config.model_by_id(model_id)
        if not model:
            raise OrchestratorError(f"Unknown model: {model_id}", status=404, code="not_found")
        if not self._host_lock.acquire(blocking=False):
            raise OrchestratorError("Another resource mutation is in progress on this host.", status=409, code="host_busy")
        try:
            mod_name = model["module"]
            probe = self.studio.probe_models()
            if not probe["studio_ok"]:
                raise OrchestratorError(f"Studio unreachable (state unknown): {probe['studio_error']}", status=503, code="studio_unknown")
            jobs = self.studio.list_jobs()
            busy = [j for j in jobs if j.get("status") in ("queued", "running") and self.studio._job_uses_module(j.get("kind", ""), mod_name)]
            if busy:
                raise OrchestratorError(f"Cannot stop module '{mod_name}': {len(busy)} job(s) queued or running.", status=409, code="model_busy")
            shared = self.config.shared_models(mod_name)
            op = self.store.create_operation("stop", model_id, step=f"releasing module {mod_name} (shared by {', '.join(shared)})")
            try:
                rel = self.studio.release_modules([mod_name], why=f"sparkDash stop {model_id}")
                mem_after = rel.get("modules") or []
                mod_after = next((m for m in mem_after if m.get("name") == mod_name), {})
                still_loaded = bool(mod_after.get("loaded"))
                final_state = "failed" if still_loaded else "completed"
                note = f"Module {mod_name} still loaded after release." if still_loaded else f"Module {mod_name} released."
                op = self.store.update_operation(op["operation_id"], state=final_state, reason=note, step=note, finished=True)
                self.store.record_event("info" if not still_loaded else "warn", "model_stop", note, {"operation_id": op["operation_id"], "module": mod_name, "shared": shared})
                if still_loaded:
                    raise OrchestratorError(note, status=409, code="release_incomplete", extra={"operation": op})
                return {**op, "released": rel.get("released", []), "shared_models": shared}
            except StudioError as exc:
                op = self.store.update_operation(op["operation_id"], state="failed", error=str(exc), step=f"failed: {exc}", finished=True)
                raise OrchestratorError(str(exc), status=502, code="studio_error", extra={"operation": op}) from None
        finally:
            self._host_lock.release()

    # ---------- job submission, idempotency, preemption ----------

    def _compute_idempotency(
        self,
        principal: str,
        tool_name: str,
        caller_params: dict[str, Any],
        explicit_key: str | None,
    ) -> tuple[str, str]:
        if explicit_key and str(explicit_key).strip():
            return "explicit:" + str(explicit_key).strip()[:160], "explicit"
        return derive_idempotency_key(principal, tool_name, caller_params), "derived_from_caller_params"

    def submit_job(
        self,
        *,
        principal: str,
        tool_name: str,
        model_id: str,
        caller_params: dict[str, Any],
        explicit_idempotency_key: str | None = None,
        title: str | None = None,
        dynamic_model: str | None = None,
        dynamic_endpoint: str | None = None,
    ) -> dict[str, Any]:
        model = self.config.model_by_id(model_id)
        if not model:
            raise OrchestratorError(f"Unknown model: {model_id}", status=404, code="not_found")
        if not model.get("enabled", True):
            raise OrchestratorError(f"Model {model_id} is disabled.", status=400, code="model_disabled")

        # Idempotency key MUST be computed strictly BEFORE server generates any random seed!
        idem_key, key_source = self._compute_idempotency(principal, tool_name, caller_params, explicit_idempotency_key)
        params_digest = hashlib.sha256(canonical_json(caller_params).encode("utf-8")).hexdigest()[:16]
        ttl_s = float(self.config.thresholds.get("idempotency_ttl_s", 86400))

        # Determine effective seed AFTER key computation (never mutates idem_key).
        seed = caller_params.get("seed")
        if seed is None and model["kind"] in ("image", "video", "voice", "music", "sound"):
            seed = random.randint(1, 2**31 - 1)
        elif seed is not None:
            seed = int(seed)

        with self._idempotency_lock:
            job, deduplicated = self.store.create_job_with_idempotency(
                idempotency_key=idem_key,
                idempotency_key_source=key_source,
                principal=principal,
                tool_name=tool_name,
                model_id=model_id,
                kind=model["kind"],
                params_digest=params_digest,
                seed=seed,
                ttl_s=ttl_s,
            )

        if deduplicated:
            # Refresh status if active and mapped to a Studio job
            if job.get("studio_job_id") and job["status"] in ACTIVE_JOB_STATES:
                job = self._sync_job_from_studio(job)
            return self._format_job_response(job, deduplicated=True)

        effective_params = dict(caller_params)
        if seed is not None:
            effective_params["seed"] = seed

        caller_info = self.resolve_caller_deployment(principal, dynamic_model=dynamic_model, dynamic_endpoint=dynamic_endpoint)

        with self._host_lock:
            # 1. Check Studio health & memory pre-check (Studio primary + OS independent)
            try:
                mem = self.studio.get_memory()
                _ = self.studio.get_state()
            except StudioError as exc:
                job = self.store.update_job(job["job_id"], status="failed", error=f"Studio unavailable: {exc}", finished=True)
                raise OrchestratorError(f"Studio unavailable: {exc}", status=503, code="studio_unavailable", extra={"job": self._format_job_response(job, False)}) from None

            proc_mem = self._meminfo_fn()
            os_avail = proc_mem.get("MemAvailable")
            studio_avail = mem.get("available_mb")
            avail_mb = min(x for x in (studio_avail, os_avail) if x is not None) if (studio_avail is not None or os_avail is not None) else None
            floor_mb = max(int(self.config.thresholds["floor_mb"]), int(mem.get("floor_mb") or 0))
            need_mb = int(model.get("estimated_need_mb") or 30000)

            pause_op: dict[str, Any] | None = None
            preempted_dep_id: str | None = None
            caller_unconfirmed = False

            # Only consider preemption if available headroom cannot comfortably hold the model above floor.
            if avail_mb is not None and (avail_mb - need_mb) < floor_mb:
                running_dep_id = self._find_running_local_deployment()
                if running_dep_id is None:
                    msg = f"Insufficient memory ({avail_mb} MB available, need ~{need_mb} MB + {floor_mb} MB floor) and no registered local LLM is running to pause."
                    job = self.store.update_job(job["job_id"], status="rejected", error=msg, finished=True)
                    self.store.record_event("warn", "resource_blocked", msg, {"job_id": job["job_id"], "model_id": model_id})
                    raise OrchestratorError(msg, status=409, code="insufficient_memory", extra={"job": self._format_job_response(job, False)})

                if not self.is_preempt_allowed(running_dep_id):
                    msg = f"Insufficient memory ({avail_mb} MB available). Local LLM '{running_dep_id}' is running, but allow_media_preempt is false."
                    job = self.store.update_job(job["job_id"], status="rejected", error=msg, finished=True)
                    self.store.record_event("warn", "preempt_denied", msg, {"job_id": job["job_id"], "deployment_id": running_dep_id})
                    raise OrchestratorError(msg, status=409, code="preempt_disabled", extra={"job": self._format_job_response(job, False)})

                # Release any idle Studio modules first before pausing an LLM.
                try:
                    self.studio.release_modules(why=f"before preempting {running_dep_id} for {model_id}")
                    mem2 = self.studio.get_memory()
                    proc2 = self._meminfo_fn()
                    avail_mb = min(x for x in (mem2.get("available_mb"), proc2.get("MemAvailable")) if x is not None)
                except (StudioError, ValueError):
                    pass

                if avail_mb is not None and (avail_mb - need_mb) < floor_mb:
                    pause_op = self._pause_deployment_for_job(running_dep_id, job)
                    preempted_dep_id = running_dep_id
                    if caller_info["status"] == "unconfirmed":
                        caller_unconfirmed = True
                        self.store.record_event(
                            "warn",
                            "caller_llm_unconfirmed",
                            f"Job {job['job_id']} triggered pause of {running_dep_id}, but caller '{principal}' LLM mapping is unconfirmed.",
                            {"job_id": job["job_id"], "principal": principal, "deployment_id": running_dep_id},
                        )
                    job = self.store.update_job(
                        job["job_id"],
                        preempted_deployment=running_dep_id,
                        pause_operation_id=pause_op["operation_id"],
                        caller_llm_unconfirmed=caller_unconfirmed,
                    )

            # 2. Submit to Studio (mark submit_attempted BEFORE HTTP POST so crash/disconnect knows to reconcile!)
            job = self.store.update_job(job["job_id"], status="submitting", submit_attempted=True)
            studio_title = title or f"mm:{job['job_id']}"
            try:
                s_job = self.studio.submit_job(model, effective_params, studio_title)
            except StudioError as exc:
                if exc.rejected:
                    job = self.store.update_job(job["job_id"], status="rejected", error=str(exc), finished=True)
                else:
                    job = self.store.update_job(job["job_id"], status="failed", error=str(exc), finished=True)
                if pause_op is not None:
                    self._run_five_step_cleanup(pause_op, job, trigger="submit_failed", skip_restore=False)
                raise OrchestratorError(str(exc), status=exc.status or 502, code="studio_submit_failed", extra={"job": self._format_job_response(job, False)}) from None

            studio_job_id = str(s_job.get("id") or "")
            if pause_op is not None:
                self.store.update_operation(pause_op["operation_id"], studio_job_id=studio_job_id, step=f"Studio accepted job {studio_job_id}")
            job = self.store.update_job(
                job["job_id"],
                studio_job_id=studio_job_id,
                status=self._map_studio_status(s_job.get("status") or "queued"),
            )
            self.store.record_event(
                "info",
                "job_submitted",
                f"Submitted {job['job_id']} -> Studio {studio_job_id} ({model_id})",
                {"job_id": job["job_id"], "studio_job_id": studio_job_id, "model_id": model_id, "preempted": preempted_dep_id},
            )
            return self._format_job_response(job, deduplicated=False)

    def _find_running_local_deployment(self) -> str | None:
        for dep in self.config.llm_deployments:
            if not dep.get("enabled", True) or dep.get("kind") == "external-readonly":
                continue
            adapter = self.adapters.get(dep["deployment_id"])
            if adapter and adapter.inspect().get("state") == "running":
                return dep["deployment_id"]
        return None

    def _pause_deployment_for_job(self, deployment_id: str, job: dict[str, Any]) -> dict[str, Any]:
        adapter = self.adapters[deployment_id]
        samples = int(self.config.thresholds.get("quiet_samples", 2))
        interval_s = float(self.config.thresholds.get("quiet_interval_s", 1.5))
        quiet = adapter.wait_quiet(samples=samples, interval_s=interval_s)
        if not quiet.get("ok"):
            msg = f"Cannot pause {deployment_id}: {quiet.get('reason')}"
            self.store.update_job(job["job_id"], status="rejected", error=msg, finished=True)
            raise OrchestratorError(msg, status=409, code="llm_not_idle")

        op = self.store.create_operation(
            "preempt",
            deployment_id,
            job_id=job["job_id"],
            state="pausing",
            owned_by_service=True,
            desired_restore_state="running",
            reason=f"Preempted for media job {job['job_id']} ({job['model_id']})",
        )
        prep = adapter.prepare_stop(op["operation_id"])
        if not prep.get("ok") or not prep.get("proof"):
            msg = f"prepareStop refused for {deployment_id}: {prep.get('reason')}"
            self.store.update_operation(op["operation_id"], state="aborted", error=msg, step=msg, finished=True)
            self.store.update_job(job["job_id"], status="rejected", error=msg, finished=True)
            raise OrchestratorError(msg, status=409, code="prepare_stop_refused")

        proof = prep["proof"]
        op = self.store.update_operation(
            op["operation_id"],
            pause_before_state=proof["before_state"],
            deployment_identity=proof["identity"],
            step="quiet check passed; pausing deployment",
        )
        stopped = adapter.stop(proof)
        if not stopped.get("ok"):
            msg = f"Failed to pause {deployment_id}: {stopped.get('reason')}"
            self.store.update_operation(op["operation_id"], state="unknown", error=msg, step=msg)
            self.store.update_job(job["job_id"], status="failed", error=msg, finished=True)
            self.store.record_event("error", "pause_failed", msg, {"operation_id": op["operation_id"], "deployment_id": deployment_id})
            raise OrchestratorError(msg, status=502, code="pause_failed")

        rel_timeout = float(self.config.thresholds.get("release_confirm_timeout_s", 90))
        rel = adapter.wait_released(proof, min_available_mb=int(self.config.thresholds["warn_mb"]), timeout_s=rel_timeout)
        if not rel.get("released"):
            msg = f"Paused {deployment_id}, but release could not be confirmed: {rel.get('evidence')}"
            self.store.update_operation(op["operation_id"], state="release_unconfirmed", paused_at=time.time(), error=msg, step=msg)
            self.store.update_job(job["job_id"], status="failed", error=msg, finished=True)
            self.store.record_event("error", "release_unconfirmed", msg, {"operation_id": op["operation_id"], "deployment_id": deployment_id})
            raise OrchestratorError(msg, status=503, code="release_unconfirmed")

        op = self.store.update_operation(
            op["operation_id"],
            state="paused",
            paused_at=time.time(),
            step=f"deployment paused and release confirmed (available_mb={rel.get('evidence', {}).get('available_mb')})",
        )
        self.store.record_event("info", "llm_paused", f"Paused {deployment_id} for {job['job_id']}", {"operation_id": op["operation_id"], "job_id": job["job_id"]})
        return op

    # ---------- job query, wait, cancel ----------

    @staticmethod
    def _map_studio_status(status: str) -> str:
        s = (status or "").lower()
        if s == "done":
            return "done"
        if s == "cancelled":
            return "cancelled"
        if s == "failed":
            return "failed"
        if s == "running":
            return "running"
        return "queued"

    def _sync_job_from_studio(self, job: dict[str, Any]) -> dict[str, Any]:
        sid = job.get("studio_job_id")
        if not sid:
            return job
        try:
            s_job = self.studio.get_job(sid)
        except StudioError:
            return job
        if s_job is None:
            # Studio restarted (in-memory queue cleared) or job purged.
            if job["status"] in ACTIVE_JOB_STATES:
                self.store.record_event("warn", "studio_job_missing", f"Studio job {sid} returned 404 (Studio may have restarted).", {"job_id": job["job_id"], "studio_job_id": sid})
                return self.store.update_job(job["job_id"], status="failed", error="Studio job no longer exists (Studio restarted).", finished=True)
            return job
        mapped = self._map_studio_status(s_job.get("status") or "")
        artifacts = self.studio.build_artifact_records(s_job) if mapped in ("done", "cancelled", "failed") else job["artifacts"]
        cancel_source = job["cancel_source"]
        if mapped == "cancelled" and not cancel_source:
            cancel_source = "media_manager" if job["job_id"] in self._cancel_requested else "external_or_unknown"
            if cancel_source == "external_or_unknown":
                self.store.record_event("warn", "external_cancel", f"Job {job['job_id']} (Studio {sid}) was cancelled externally (e.g. memguard or Studio UI).", {"job_id": job["job_id"], "studio_job_id": sid})
        finished = mapped in TERMINAL_JOB_STATES
        return self.store.update_job(
            job["job_id"],
            status=mapped,
            artifacts=artifacts,
            error=s_job.get("error") or job["error"],
            cancel_source=cancel_source,
            finished=finished,
        )

    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise OrchestratorError(f"Unknown job: {job_id}", status=404, code="not_found")
        if job["status"] in ACTIVE_JOB_STATES:
            job = self._sync_job_from_studio(job)
        return self._format_job_response(job, deduplicated=False)

    def wait_for_job(
        self,
        job_id: str,
        *,
        timeout_s: float | None = None,
        is_disconnected: Callable[[], bool] | None = None,
        principal: str = "",
        dynamic_model: str | None = None,
        dynamic_endpoint: str | None = None,
    ) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise OrchestratorError(f"Unknown job: {job_id}", status=404, code="not_found")
        max_wait = float(timeout_s if timeout_s is not None else self.config.thresholds.get("job_wait_default_s", 600))
        poll_s = max(0.05, float(self.config.thresholds.get("job_wait_poll_s", 1.0)))
        start = time.monotonic()

        caller_info = self.resolve_caller_deployment(principal, dynamic_model=dynamic_model, dynamic_endpoint=dynamic_endpoint) if principal else {"status": "unconfirmed", "deployment_id": None}
        paused_dep = job.get("preempted_deployment")
        pause_op_id = job.get("pause_operation_id")
        max_pause_s = float(self.config.thresholds.get("max_pause_s", 900))

        # If caller LLM IS confirmed to be the paused deployment, ignore short client timeout override (stay bounded by max_pause_s).
        block_until_restored = bool(paused_dep and caller_info.get("status") == "confirmed" and caller_info.get("deployment_id") == paused_dep)
        if block_until_restored:
            max_wait = max(max_wait, max_pause_s)

        while True:
            if is_disconnected and is_disconnected():
                if paused_dep and pause_op_id:
                    with self._host_lock:
                        op = self.store.get_operation(pause_op_id)
                        if op and op["state"] in ("paused", "pausing"):
                            self._run_five_step_cleanup(op, job, trigger="client_disconnect", skip_restore=False)
                # Non-preempted disconnect intentionally leaves background Studio job running.
                raise OrchestratorError("Client disconnected.", status=499, code="client_disconnected")

            job = self._sync_job_from_studio(job)

            if paused_dep and pause_op_id:
                op = self.store.get_operation(pause_op_id)
                paused_at = (op or {}).get("paused_at") or start
                if op and op["state"] == "paused" and (time.time() - paused_at) >= max_pause_s:
                    with self._host_lock:
                        cleanup_op = self._run_five_step_cleanup(op, job, trigger="max_pause_exceeded", skip_restore=False)
                    job = self.store.get_job(job_id) or job
                    return {**self._format_job_response(job, False), "pause_operation": cleanup_op, "max_pause_exceeded": True}

            if job["status"] in TERMINAL_JOB_STATES:
                if paused_dep and pause_op_id:
                    with self._host_lock:
                        op = self.store.get_operation(pause_op_id)
                        if op and op["state"] in ("paused", "restore_failed"):
                            # Must check global Studio queue (ThermalStop auto-requeue defense!), actively release module, then restore LLM BEFORE returning!
                            cleanup_op = self._run_five_step_cleanup(op, job, trigger="job_terminal", skip_restore=False)
                            restore_ok = cleanup_op["state"] == "completed"
                            job = self.store.update_job(job_id, restore_status=cleanup_op["state"])
                            if not restore_ok:
                                self.store.record_event(
                                    "error",
                                    "restore_failed_no_recipient",
                                    f"Job {job_id} finished, artifacts saved, but restoring {paused_dep} ended in '{cleanup_op['state']}'. Agent cannot receive tool reply while LLM is down.",
                                    {"job_id": job_id, "operation_id": pause_op_id, "restore_state": cleanup_op["state"]},
                                )
                                raise OrchestratorError(
                                    f"Job finished and artifacts persisted, but restoring {paused_dep} did not complete ({cleanup_op['state']}). Check sparkDash.",
                                    status=503,
                                    code="restore_failed",
                                    extra={"job": self._format_job_response(job, False), "operation": cleanup_op},
                                )
                return self._format_job_response(job, False)

            if (time.monotonic() - start) >= max_wait:
                if block_until_restored:
                    # Wait loop hit max_pause_s while caller LLM is paused -> trigger safe cleanup.
                    with self._host_lock:
                        op = self.store.get_operation(pause_op_id) if pause_op_id else None
                        if op and op["state"] == "paused":
                            self._run_five_step_cleanup(op, job, trigger="wait_limit_reached", skip_restore=False)
                return {**self._format_job_response(job, False), "timed_out": True}
            time.sleep(poll_s)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise OrchestratorError(f"Unknown job: {job_id}", status=404, code="not_found")
        self._cancel_requested.add(job_id)
        if job.get("studio_job_id") and job["status"] in ACTIVE_JOB_STATES:
            try:
                self.studio.cancel_job(job["studio_job_id"])
            except StudioError as exc:
                self.store.record_event("warn", "cancel_error", f"Studio cancel failed for {job['studio_job_id']}: {exc}", {"job_id": job_id})
        job = self.store.update_job(job_id, status="cancelled", cancel_source="user", finished=True)
        if job.get("pause_operation_id"):
            with self._host_lock:
                op = self.store.get_operation(job["pause_operation_id"])
                if op and op["state"] == "paused":
                    self._run_five_step_cleanup(op, job, trigger="user_cancel", skip_restore=False)
        return self._format_job_response(self.store.get_job(job_id) or job, False)

    # ---------- 5-step preempted cleanup (§3.2) ----------

    def _run_five_step_cleanup(
        self,
        op: dict[str, Any],
        job: dict[str, Any] | None,
        *,
        trigger: str,
        skip_restore: bool = False,
    ) -> dict[str, Any]:
        """Exact 5-step order from REVIEW-v4.md §3.2 (+ global queue ThermalStop defense)."""
        op_id = op["operation_id"]
        dep_id = op["target"]
        studio_job_id = (job or {}).get("studio_job_id") or op.get("studio_job_id")
        adapter = self.adapters.get(dep_id)

        # Step 1: record trigger, job ID, deployment, ownership
        op = self.store.update_operation(
            op_id,
            studio_job_id=studio_job_id,
            step=f"step1[{trigger}]: job={(job or {}).get('job_id')} studio_job={studio_job_id} dep={dep_id}",
        )

        # Step 2 & 3: Determine job state; cancel ANY non-terminal job (even if model not loaded yet!).
        # Skip cancel ONLY if terminal, or confirmed never submitted / explicitly rejected.
        cancel_ok = True
        if studio_job_id:
            try:
                s_job = self.studio.get_job(studio_job_id)
                if s_job is not None and s_job.get("status") not in ("done", "failed", "cancelled"):
                    op = self.store.update_operation(op_id, step=f"step2: cancelling non-terminal Studio job {studio_job_id} (status={s_job.get('status')})")
                    self.studio.cancel_job(studio_job_id)
                    # Wait for Studio terminal confirmation
                    deadline = time.monotonic() + min(30.0, float(self.config.thresholds.get("release_confirm_timeout_s", 90)))
                    confirmed = False
                    while time.monotonic() <= deadline:
                        cur_s = self.studio.get_job(studio_job_id)
                        if cur_s is None or cur_s.get("status") in ("done", "failed", "cancelled"):
                            confirmed = True
                            break
                        time.sleep(0.5)
                    cancel_ok = confirmed
                else:
                    op = self.store.update_operation(op_id, step=f"step3: skip cancel (Studio job {studio_job_id} terminal or absent)")
            except StudioError as exc:
                cancel_ok = False
                op = self.store.update_operation(op_id, step=f"step2: cancel/query failed: {exc}")
        elif job is not None and job.get("submit_attempted") and job.get("status") != "rejected":
            # POST /api/jobs was sent before we got job_id -> MUST reconcile GET /api/jobs!
            try:
                all_jobs = self.studio.list_jobs()
                active_matches = [j for j in all_jobs if j.get("status") in ("queued", "running") and job["job_id"] in str(j.get("title") or "")]
                if active_matches:
                    for m in active_matches:
                        self.studio.cancel_job(str(m.get("id")))
                    still = [j for j in self.studio.list_jobs() if j.get("status") in ("queued", "running") and job["job_id"] in str(j.get("title") or "")]
                    cancel_ok = len(still) == 0
                    op = self.store.update_operation(op_id, step=f"step2: reconciled {len(active_matches)} in-flight submission(s), cancel_ok={cancel_ok}")
                else:
                    op = self.store.update_operation(op_id, step="step3: reconciled GET /api/jobs, no matching non-terminal job")
            except StudioError as exc:
                cancel_ok = False
                op = self.store.update_operation(op_id, step=f"step2: cannot reconcile GET /api/jobs: {exc}")
        else:
            op = self.store.update_operation(op_id, step="step3: skip cancel (never submitted or explicitly rejected)")

        # Global Studio queue defense (M0 finding: Studio ThermalStop auto-requeues a NEW job_id!)
        try:
            active_global = [j for j in self.studio.list_jobs() if j.get("status") in ("queued", "running")]
            if active_global:
                op = self.store.update_operation(op_id, step=f"step2b: global Studio queue still has {len(active_global)} active job(s); cancelling/holding")
                for gj in active_global:
                    if str(gj.get("id")) != str(studio_job_id) and trigger in ("max_pause_exceeded", "client_disconnect"):
                        self.studio.cancel_job(str(gj.get("id")))
                active_global = [j for j in self.studio.list_jobs() if j.get("status") in ("queued", "running")]
                if active_global:
                    cancel_ok = False
        except StudioError as exc:
            cancel_ok = False
            op = self.store.update_operation(op_id, step=f"step2b: global queue check failed: {exc}")

        if not cancel_ok:
            msg = "Unable to confirm all media jobs reached terminal state; keeping LLM paused."
            op = self.store.update_operation(op_id, state="release_unconfirmed", error=msg, step=msg)
            self.store.record_event("error", "release_unconfirmed", msg, {"operation_id": op_id, "deployment_id": dep_id})
            return op

        # Step 4: ACTIVELY trigger media module release, then confirm with Studio + OS/process evidence.
        modules_released = False
        try:
            self.studio.release_modules(why=f"media-manager cleanup ({trigger}) for {op_id}")
            deadline = time.monotonic() + float(self.config.thresholds.get("release_confirm_timeout_s", 90))
            while time.monotonic() <= deadline:
                mem = self.studio.get_memory()
                proc_mem = self._meminfo_fn()
                loaded_media = [m["name"] for m in (mem.get("modules") or []) if m.get("name") in ("comfy", "voice", "music") and m.get("loaded")]
                avail = min(x for x in (mem.get("available_mb"), proc_mem.get("MemAvailable")) if x is not None) if (mem.get("available_mb") is not None or proc_mem.get("MemAvailable") is not None) else None
                min_mem = int((self.config.deployment_by_id(dep_id) or {}).get("min_restore_mem_mb") or self.config.thresholds["warn_mb"])
                if not loaded_media and (avail is None or avail >= min_mem):
                    modules_released = True
                    op = self.store.update_operation(op_id, step=f"step4: media modules released (available_mb={avail})")
                    break
                time.sleep(1.0)
        except StudioError as exc:
            op = self.store.update_operation(op_id, step=f"step4: module release failed: {exc}")

        if not modules_released:
            msg = "Media modules or host memory not confirmed released; keeping LLM paused."
            op = self.store.update_operation(op_id, state="release_unconfirmed", error=msg, step=msg)
            self.store.record_event("error", "release_unconfirmed", msg, {"operation_id": op_id, "deployment_id": dep_id})
            return op

        if skip_restore:
            return op

        # Step 5: Verify state/identity (§2.2), then restore original LLM & close operation record.
        if adapter is None:
            return self.store.update_operation(op_id, state="unknown", error=f"Missing adapter for {dep_id}")
        cur = adapter.inspect()
        if cur["state"] == "running":
            op = self.store.update_operation(op_id, state="closed_external_start", reason="Deployment already running externally; closed without restart.", step="step5: already running externally", finished=True)
            self.store.record_event("warn", "recovery_external_start", f"{dep_id} already running externally; closed {op_id}", {"operation_id": op_id})
            return op
        if not adapter.identity_matches(op.get("deployment_identity")):
            op = self.store.update_operation(op_id, state="unknown", error="Deployment identity changed; refusing restore.", step="step5: identity mismatch")
            self.store.record_event("error", "recovery_identity_mismatch", f"Identity changed for {dep_id}", {"operation_id": op_id})
            return op

        proof = {
            "operation_id": op_id,
            "deployment_id": dep_id,
            "identity": op.get("deployment_identity"),
            "min_restore_mem_mb": int((self.config.deployment_by_id(dep_id) or {}).get("min_restore_mem_mb") or 0),
        }
        op = self.store.update_operation(op_id, state="restoring", step=f"step5: restoring {dep_id}")
        restored = adapter.restore(proof, self.logs_dir, timeout_s=float(self.config.thresholds.get("restore_wait_timeout_s", 240)))
        if not restored.get("ok"):
            msg = f"Restore failed for {dep_id}: {restored.get('reason')}"
            op = self.store.update_operation(op_id, state="restore_failed", error=msg, step=msg)
            self.store.record_event("error", "restore_failed", msg, {"operation_id": op_id, "deployment_id": dep_id})
            return op

        op = self.store.update_operation(op_id, state="completed", error=None, reason="Restored and verified healthy.", step=f"step5: {dep_id} restored healthy", finished=True)
        self.store.record_event("info", "llm_restored", f"Restored {dep_id} after {op_id}", {"operation_id": op_id, "deployment_id": dep_id})
        return op

    # ---------- release_unconfirmed periodic recheck & manual recovery (§3.3) ----------

    def list_recoveries(self) -> list[dict[str, Any]]:
        max_pause = float(self.config.thresholds.get("max_pause_s", 900))
        out: list[dict[str, Any]] = []
        for op in self.store.list_open_pause_operations():
            paused_at = op.get("paused_at") or op.get("created_at")
            elapsed = max(0.0, time.time() - paused_at) if paused_at else 0.0
            exceeded = elapsed >= max_pause
            dep_id = op["target"]
            adapter = self.adapters.get(dep_id)
            mem = self._meminfo_fn()
            out.append(
                {
                    **op,
                    "elapsed_paused_s": round(elapsed, 1),
                    "max_pause_s": max_pause,
                    "max_pause_exceeded": exceeded,
                    "exceeded_message": (
                        "Paused beyond max limit because media resources have not been confirmed released."
                        if (op["state"] == "release_unconfirmed" and exceeded)
                        else None
                    ),
                    "occupancy_snapshot": {
                        "mem_available_mb": mem.get("MemAvailable"),
                        "mem_free_mb": mem.get("MemFree"),
                        "deployment_state": adapter.inspect().get("state") if adapter else "unknown",
                    },
                }
            )
        return out

    def periodic_recheck_once(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not self._host_lock.acquire(blocking=False):
            return results
        try:
            for op in self.store.list_open_pause_operations():
                if op["state"] in ("release_unconfirmed", "restore_failed"):
                    job = self.store.get_job(op["job_id"]) if op.get("job_id") else None
                    results.append(self._run_five_step_cleanup(op, job, trigger="periodic_recheck", skip_restore=False))
        finally:
            self._host_lock.release()
        return results

    def recheck_and_restore(self, operation_id: str) -> dict[str, Any]:
        """Safe default manual button: re-runs cancel/release/confirm; refuses restore if unconfirmed."""
        with self._host_lock:
            op = self.store.get_operation(operation_id)
            if not op:
                raise OrchestratorError(f"Unknown operation: {operation_id}", status=404, code="not_found")
            if op["state"] in ("completed", "closed_external_start", "aborted"):
                return op
            job = self.store.get_job(op["job_id"]) if op.get("job_id") else None
            return self._run_five_step_cleanup(op, job, trigger="manual_recheck", skip_restore=False)

    def force_restore(self, operation_id: str, *, confirmed: bool, ack_risk: bool, actor: str = "admin") -> dict[str, Any]:
        """High-risk admin action: requires explicit confirmation & risk acknowledgement + audit log."""
        if not confirmed or not ack_risk:
            raise OrchestratorError(
                "Force restore requires explicit confirmation (confirmed=true) and OOM risk acknowledgement (ack_risk=true).",
                status=400,
                code="confirmation_required",
            )
        with self._host_lock:
            op = self.store.get_operation(operation_id)
            if not op:
                raise OrchestratorError(f"Unknown operation: {operation_id}", status=404, code="not_found")
            dep_id = op["target"]
            adapter = self.adapters.get(dep_id)
            if not adapter:
                raise OrchestratorError(f"No adapter for {dep_id}", status=404, code="not_found")
            cur = adapter.inspect()
            if cur["state"] == "running":
                return self.store.update_operation(op["operation_id"], state="closed_external_start", step="force_restore: already running externally", finished=True)
            if not adapter.identity_matches(op.get("deployment_identity")):
                raise OrchestratorError("Deployment identity mismatch; refusing even force restore.", status=409, code="identity_mismatch")

            mem_snap = self._meminfo_fn()
            self.store.record_event(
                "warn",
                "force_restore_invoked",
                f"Admin '{actor}' invoked FORCE RESTORE for {dep_id} (op={operation_id})",
                {"operation_id": operation_id, "deployment_id": dep_id, "actor": actor, "mem_available_mb": mem_snap.get("MemAvailable")},
            )
            proof = {
                "operation_id": op["operation_id"],
                "deployment_id": dep_id,
                "identity": op.get("deployment_identity"),
                "min_restore_mem_mb": 0,  # Explicit admin override after OOM risk acknowledgement
            }
            restored = adapter.restore(proof, self.logs_dir, timeout_s=float(self.config.thresholds.get("restore_wait_timeout_s", 240)))
            if not restored.get("ok"):
                msg = f"Force restore failed: {restored.get('reason')}"
                return self.store.update_operation(op["operation_id"], state="restore_failed", error=msg, step=msg)
            return self.store.update_operation(op["operation_id"], state="completed", error=None, reason="Force restored by admin.", step=f"force_restore by {actor} succeeded", finished=True)

    # ---------- artifact lookup ----------

    def get_artifact_file(self, job_id: str, index: int) -> tuple[Path, str]:
        job = self.store.get_job(job_id)
        if not job:
            raise OrchestratorError(f"Unknown job: {job_id}", status=404, code="not_found")
        if job["status"] in ACTIVE_JOB_STATES:
            job = self._sync_job_from_studio(job)
        artifacts = job.get("artifacts") or []
        if index < 0 or index >= len(artifacts):
            raise OrchestratorError("Artifact index not found.", status=404, code="not_found")
        rel = artifacts[index].get("path") or ""
        try:
            resolved = self.studio.resolve_artifact_path(rel)
        except StudioError as exc:
            raise OrchestratorError(str(exc), status=exc.status or 403, code="forbidden_path") from None
        if not resolved.is_file():
            raise OrchestratorError("Artifact file missing on disk.", status=404, code="not_found")
        return resolved, str(artifacts[index].get("mime") or "application/octet-stream")

    @staticmethod
    def _format_job_response(job: dict[str, Any], deduplicated: bool) -> dict[str, Any]:
        return {
            "job_id": job["job_id"],
            "studio_job_id": job["studio_job_id"],
            "model_id": job["model_id"],
            "kind": job["kind"],
            "status": job["status"],
            "seed": job["seed"],
            "idempotency": {
                "key_source": job["idempotency_key_source"],
                "deduplicated": deduplicated,
            },
            "cancel_source": job["cancel_source"],
            "preempted_deployment": job["preempted_deployment"],
            "pause_operation_id": job["pause_operation_id"],
            "caller_llm_unconfirmed": job["caller_llm_unconfirmed"],
            "restore_status": job["restore_status"],
            "artifacts": job["artifacts"],
            "error": job["error"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "finished_at": job["finished_at"],
        }
