from __future__ import annotations

import contextlib
import os
import re

from src.kernel.config import log
from src.kernel.owner_db import owner_db
from src.domains.runtime.engine import backend_health
from src.domains.runtime.engine.backend_capability import (
    is_missing_cli_error,
    canonical_engine_type,
)
from src.domains.runtime.engine.finish_reason_terms import (
    FINISH_PROVIDER_EMPTY_RESPONSE,
    is_retriable_finish_reason,
)
from src.domains.runtime.engine.provider_check import (
    EMPTY_RESPONSE_REASON,
    classify_provider_response,
    is_empty_provider_response,
    is_engine_declared_empty_response,
)

DEFAULT_FAILOVER_MAX = 2

_STARTUP_RE = re.compile(
    r"(engine\s+startup\s+failed|pre_exec\s+failed|spawn\s+failed|"
    r"failed\s+to\s+start\s+(?:the\s+)?engine|backend\s+(?:not\s+available|unavailable))",
    re.I)

_PRE_EXECUTION_RE = re.compile(
    r"^\s*(?:\[skill_mismatch\]|dependency\s+check\s+failed|"
    r"workspace\s+baseline|credential_\w+|platform_not_registered|empty_repo|"
    r"task\s+terminated\s+by\s+server)",
    re.I)
_ENGINE_EXECUTED_RE = re.compile(r"(engine\s+exit_code=|engine\s+errors:|no\s+done\s+event)", re.I)


def _failover_max() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_BACKEND_FAILOVER_MAX", DEFAULT_FAILOVER_MAX)))
    except (TypeError, ValueError):
        return DEFAULT_FAILOVER_MAX


def has_execution_evidence(text: str, exit_code=None) -> bool:
    s = str(text or "")
    if _PRE_EXECUTION_RE.search(s):
        return False
    if _ENGINE_EXECUTED_RE.search(s):
        return True
    try:
        return int(exit_code) >= 0
    except (TypeError, ValueError):
        return False


def is_backend_unavailable_error(text: str) -> bool:
    s = str(text or "")
    if not s:
        return False
    if is_missing_cli_error(s):
        return True
    return bool(_STARTUP_RE.search(s))


def _db():
    return owner_db("runtime")


def _lock():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        return db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db_lock
    return db_lock


def _runtime_name(runtime_id: int) -> str:
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _release_half_open(rid: int, text: str, exit_code) -> None:
    executed = has_execution_evidence(text, exit_code)
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            backend_health.note_claim_outcome(c, rid, backend_failed=False,
                                              executed=executed)
            d.commit()
    except Exception as e:
        log.debug(f"backend_failover: release half-open failed (runtime={rid}): {e}")


def _is_engine_crash_errors(task_errors) -> bool:
    from src.domains.runtime.agents.failure_info import (
        ENGINE_FAILURE_CATEGORY_ENGINE_CRASH, engine_failure_category)
    return engine_failure_category(task_errors) == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH


def _obs_span(name: str, attrs: dict | None = None):
    try:
        from src.kernel.otel import feature_span
    except ImportError as _e:
        log.debug("backend failover otel unavailable: %s", type(_e).__name__)
        return contextlib.nullcontext()
    return feature_span(name, attrs)


def _obs_profile(labels: dict):
    try:
        from src.kernel.profiling import feature_profile
    except ImportError as _e:
        log.debug("backend failover profile unavailable: %s", type(_e).__name__)
        return contextlib.nullcontext()
    return feature_profile(labels)


def _record_failover_metric(outcome: str, engine_crash: bool) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_engine_failover
    except ImportError as _e:
        log.debug("backend failover metrics unavailable: %s", type(_e).__name__)
        return
    record_engine_failover(outcome, engine_crash)


def handle_task_failure(task_id: str, task: dict | None, error, exit_code=-1,
                        error_kind: str = "", task_errors=None) -> str:
    engine_crash = _is_engine_crash_errors(task_errors)
    attrs = {"feature": "engine_failover",
             "operation": "handle_task_failure",
             "engine_crash": "true" if engine_crash else "false"}
    with _obs_span("engine_failover.handle_failure", attrs), \
            _obs_profile({"feature": "engine_failover",
                          "operation": "handle_task_failure",
                          "engine_crash": "true" if engine_crash else "false"}):
        outcome = _handle_task_failure_impl(
            task_id, task, error, exit_code=exit_code,
            error_kind=error_kind, task_errors=task_errors)
        _record_failover_metric(outcome, engine_crash)
        return outcome


def _handle_task_failure_impl(task_id: str, task: dict | None, error,
                              exit_code=-1, error_kind: str = "",
                              task_errors=None) -> str:
    if not task:
        return "not_backend"
    rid = int(task.get("runtime_id") or 0)
    if not rid:
        return "not_backend"

    text = str(error or "")
    _engine_crash = _is_engine_crash_errors(task_errors)
    if not _engine_crash and (
            is_retriable_finish_reason(error_kind)
            or classify_provider_response(text).get("kind")):
        _release_half_open(rid, text, exit_code)
        return _handle_provider_empty_failover(
            task_id, task, text, error_kind=error_kind)
    if not _engine_crash and not is_backend_unavailable_error(text):
        _release_half_open(rid, text, exit_code)
        return "not_backend"

    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status, attempts, event_seq, pool_tag, pool_agent_type, agent_type "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"backend_failover: load task {task_id} failed: {e}")
        return "not_backend"
    if not row:
        return "not_backend"
    status, attempts, _event_seq, _pool_tag, _pool_agent_type, _agent_type = row
    if status == "queued":
        if _engine_crash:
            _persist_engine_anomaly(task_id, task_errors)
        return "already_requeued"
    if status != "running":
        return "not_backend"

    engine = _runtime_name(rid) or str(task.get("engine_name_snapshot") or "") or "-"
    reason = (text or ("engine crash" if _engine_crash else ""))[:500]
    attempts = int(attempts or 0)
    max_attempts = _failover_max()
    _code_prefix = "ENGINE_CRASH" if _engine_crash else "BACKEND_UNAVAILABLE"
    _exhausted_note = ("engine crash and failover attempts exhausted; task will be failed"
                       if _engine_crash else
                       "backend unavailable and failover attempts exhausted; task will be failed")

    circuit = backend_health.note_backend_failure(rid, reason)
    if attempts >= max_attempts:
        _append_error(task_id, {
            "error_code": f"{_code_prefix}_EXHAUSTED",
            "attempts": attempts,
            "max": max_attempts,
            "runtime_id": rid,
            "engine": canonical_engine_type(engine) or engine,
            "reason": reason[:120],
            "note": _exhausted_note,
        })
        log.warning(
            f"{_code_prefix}_EXHAUSTED: task_id={task_id} runtime_id={rid} engine={engine} "
            f"attempts={attempts}/{max_attempts} reason={reason[:120]}")
        return "exhausted"

    if not _requeue_with_recheck(task_id, "backend_failover"):
        return "not_backend"
    if _engine_crash:
        _persist_engine_anomaly(task_id, task_errors)
    _append_error(task_id, {
        "error_code": f"{_code_prefix}_FAILOVER",
        "attempt": attempts + 1,
        "max": max_attempts,
        "runtime_id": rid,
        "engine": canonical_engine_type(engine) or engine,
        "reason": reason[:120],
        "note": "requeued to another healthy runtime; failed runtime circuit-opened",
    })
    log.info(
        f"{_code_prefix}_FAILOVER_REQUEUE: task_id={task_id} runtime_id={rid} engine={engine} "
        f"attempt={attempts + 1}/{max_attempts} "
        f"circuit_open_until={circuit.get('circuit_open_until', '')}")
    return "requeued"


def structured_empty_kind(task_errors) -> str:
    kinds = set()
    for entry in task_errors or []:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("error_kind") or "").strip().lower()
        if kind:
            kinds.add(kind)
    return FINISH_PROVIDER_EMPTY_RESPONSE if FINISH_PROVIDER_EMPTY_RESPONSE in kinds else ""


def provider_empty_response_text(task_errors) -> str:
    for entry in task_errors or []:
        if not isinstance(entry, dict):
            continue
        msg = str(entry.get("message") or entry.get("error") or "")
        if str(entry.get("error_kind") or "").strip().lower() \
                == FINISH_PROVIDER_EMPTY_RESPONSE:
            if not is_empty_provider_response(msg):
                msg = (msg + " " + EMPTY_RESPONSE_REASON).strip()
            return msg
        if is_engine_declared_empty_response(msg):
            return msg
    return ""


def recover_provider_empty_on_complete(task_id: str, task: dict | None,
                                       exit_code=1, task_errors=None,
                                       structured_kind: str = "") -> str:
    from src.domains.runtime.agents.failure_info import (
        ENGINE_FAILURE_CATEGORY_ENGINE_CRASH, engine_failure_category)
    if engine_failure_category(task_errors) == ENGINE_FAILURE_CATEGORY_ENGINE_CRASH:
        return handle_task_failure(
            task_id, task,
            provider_empty_response_text(task_errors) or "engine crash",
            exit_code, task_errors=task_errors)
    coded = str(structured_kind or "").strip().lower() \
        or structured_empty_kind(task_errors)
    if coded and coded != FINISH_PROVIDER_EMPTY_RESPONSE:
        return "not_backend"
    text = provider_empty_response_text(task_errors)
    if not coded and not text:
        return "not_backend"
    return handle_task_failure(task_id, task, text, exit_code,
                               error_kind=coded, task_errors=task_errors)


def _engine_label(rid: int, task: dict) -> str:
    engine = _runtime_name(rid) or str(task.get("engine_name_snapshot") or "") or "-"
    try:
        return canonical_engine_type(engine) or engine
    except Exception:
        return engine


def _requeue_with_recheck(task_id: str, label: str) -> bool:
    from src.domains.runtime.engine.transient_retry import _do_requeue
    _do_requeue(task_id)
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception as e:
        log.debug(f"{label}: requeue recheck failed (task={task_id}): {e}")
        return True
    if row and row[0] == "queued":
        return True
    log.warning(f"{label}: requeue task {task_id} did not reach queued "
                f"(status={row[0] if row else 'vanished'})")
    return False


def _provider_empty_task_state(task_id: str) -> tuple[str, int] | None:
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status, attempts FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"backend_failover: load task {task_id} failed: {e}")
        return None
    if not row:
        return None
    return str(row[0] or ""), int(row[1] or 0)


def _provider_empty_tool_count(task_id: str, attempts: int) -> int:
    try:
        from src.domains.runtime.engine.checkpoint import last_tool_count
        return last_tool_count(task_id, attempt=attempts)
    except Exception as e:
        log.debug(f"backend_failover: provider empty tool count skipped (task={task_id}): {e}")
        return 0


def _observe_provider_empty(task_id: str, text: str, engine: str,
                            tool_count: int, decision: dict) -> None:
    try:
        from src.kernel import provider_empty_metrics
        provider_empty_metrics.record_provider_empty_response(
            text, task_id=task_id, engine=engine, tool_count=tool_count,
            outcome="requeued" if decision["recover"] else "exhausted")
    except Exception as e:
        log.debug(f"backend_failover: provider empty observability failed (task={task_id}): {e}")


def _note_provider_empty_exhausted(task_id: str, rid: int, engine: str, text: str,
                                   attempts: int, max_attempts: int,
                                   tool_count: int) -> str:
    _append_error(task_id, {
        "error_code": "PROVIDER_EMPTY_RESPONSE_EXHAUSTED",
        "attempts": attempts, "max": max_attempts,
        "runtime_id": rid, "engine": engine, "tool_count": tool_count,
        "reason": text[:120],
        "note": "provider returned no content; retry budget exhausted; task will be failed",
    })
    log.warning(
        f"PROVIDER_EMPTY_RESPONSE_EXHAUSTED: task_id={task_id} runtime_id={rid} "
        f"engine={engine} attempts={attempts}/{max_attempts} "
        f"tool_count={tool_count} reason={text[:120]}")
    return "exhausted"


def _requeue_provider_empty(task_id: str, rid: int, engine: str, text: str,
                            attempts: int, max_attempts: int, tool_count: int,
                            decision: dict) -> str:
    if not _requeue_with_recheck(task_id, "backend_failover provider-empty"):
        return "not_backend"
    _append_error(task_id, {
        "error_code": "PROVIDER_EMPTY_RESPONSE_REQUEUE",
        "attempt": attempts + 1, "max": max_attempts,
        "runtime_id": rid, "engine": engine, "tool_count": tool_count,
        "resume_from_checkpoint": bool(decision["resume_from_checkpoint"]),
        "reason": text[:120],
        "note": "provider returned no content; requeued to another healthy runtime; "
                + ("decision: resume from checkpoint" if decision["resume_from_checkpoint"]
                   else "decision: retry from scratch"),
    })
    log.warning(
        f"PROVIDER_EMPTY_RESPONSE_REQUEUE: task_id={task_id} runtime_id={rid} "
        f"engine={engine} attempt={attempts + 1}/{max_attempts} "
        f"tool_count={tool_count} "
        f"resume_from_checkpoint={decision['resume_from_checkpoint']}")
    return "requeued"


def _handle_provider_empty_failover(task_id: str, task: dict, text: str,
                                    error_kind: str = "") -> str:
    if not (is_retriable_finish_reason(error_kind)
            or is_retriable_finish_reason(
                classify_provider_response(text).get("kind"))):
        return "not_backend"
    rid = int(task.get("runtime_id") or 0)
    state = _provider_empty_task_state(task_id)
    if state is None:
        return "not_backend"
    status, attempts = state
    if status == "queued":
        return "already_requeued"
    if status != "running":
        return "not_backend"

    tool_count = _provider_empty_tool_count(task_id, attempts)
    max_attempts = _failover_max()
    from src.domains.runtime.engine.recovery import provider_empty_recovery_decision
    decision = provider_empty_recovery_decision(attempts, max_attempts, tool_count)
    engine = _engine_label(rid, task)
    _observe_provider_empty(task_id, text, engine, tool_count, decision)
    if not decision["recover"]:
        return _note_provider_empty_exhausted(
            task_id, rid, engine, text, attempts, max_attempts, tool_count)
    return _requeue_provider_empty(
        task_id, rid, engine, text, attempts, max_attempts, tool_count, decision)


def _persist_engine_anomaly(task_id: str, task_errors) -> None:
    try:
        from src.domains.runtime.agents.failure_info import engine_anomaly_task_entry
        entry = engine_anomaly_task_entry(task_errors)
        if entry:
            _append_error(task_id, entry)
    except Exception as e:
        log.warning(f"backend_failover: persist engine anomaly failed for {task_id}: {e}")


def _append_error(task_id: str, entry: dict) -> None:
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(task_id, entry)
    except Exception as e:
        log.warning(f"backend_failover: append task error failed for {task_id}: {e}")
