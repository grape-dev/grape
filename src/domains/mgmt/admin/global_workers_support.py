from __future__ import annotations

import importlib
import json
import re

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.env_values import env_int

_FACADE_MODULE = "src.domains.mgmt.admin.global_workers_routes"


def facade():
    return importlib.import_module(_FACADE_MODULE)


_GOVERNANCE = {"legacy", "review"}


_WORKER_SCAN_TIMEOUT_SEC_DEFAULT = 120
_WORKER_KILL_TIMEOUT_SEC_DEFAULT = 120


def worker_scan_timeout_sec() -> int:
    return env_int("WORKER_SCAN_TIMEOUT_SEC",
                   _WORKER_SCAN_TIMEOUT_SEC_DEFAULT, minimum=5)


def worker_kill_timeout_sec() -> int:
    return env_int("WORKER_KILL_TIMEOUT_SEC",
                   _WORKER_KILL_TIMEOUT_SEC_DEFAULT, minimum=5)


WORKER_SCAN_TIMEOUT_SEC = worker_scan_timeout_sec()
WORKER_KILL_TIMEOUT_SEC = worker_kill_timeout_sec()

_SCAN_JOB_TIMEOUT_SEC_DEFAULT = 600
_SCAN_JOB_TIMEOUT_SEC_FLOOR_DEFAULT = 60


def scan_job_timeout_floor() -> int:
    return env_int("SCAN_JOB_TIMEOUT_FLOOR",
                   _SCAN_JOB_TIMEOUT_SEC_FLOOR_DEFAULT, minimum=5)


def scan_job_timeout_sec() -> int:
    return max(scan_job_timeout_floor(),
               env_int("SCAN_JOB_TIMEOUT_SEC", _SCAN_JOB_TIMEOUT_SEC_DEFAULT,
                       minimum=1))


SCAN_JOB_TIMEOUT_SEC_FLOOR = scan_job_timeout_floor()
SCAN_JOB_TIMEOUT_SEC_DEFAULT = scan_job_timeout_sec()

PROBE_EVENT_RETENTION_DAYS_DEFAULT = 30
SCAN_JOB_RETENTION_DAYS_DEFAULT = 30

MAINTENANCE_PURGE_INTERVAL_SEC = 3600


def probe_event_retention_days() -> int:
    return env_int("PROBE_EVENT_RETENTION_DAYS",
                   PROBE_EVENT_RETENTION_DAYS_DEFAULT, minimum=1)


def scan_job_retention_days() -> int:
    fallback = probe_event_retention_days()
    return env_int("SCAN_JOB_RETENTION_DAYS", fallback, minimum=1)


def maintenance_purge_interval_sec() -> int:
    return env_int("WORKER_MAINTENANCE_PURGE_INTERVAL_SEC",
                   MAINTENANCE_PURGE_INTERVAL_SEC, minimum=60)


def _admin_user(admin: dict) -> dict:
    return {"id": admin.get("id"), "username": admin.get("username") or "",
            "token_type": "admin", "org_id": "", "org_role": "admin"}


def _command(token: str) -> str:
    from src.domains.mgmt.public import get_server_base_url
    base = (get_server_base_url() or "").rstrip("/")
    if not base:
        return ""
    return (f"curl -fsSL {base}/api/runtime/install | bash -s -- "
            f"--token {token} --server {base}")


def _validate_governance(value: str) -> str:
    v = (value or "").strip().lower()
    if v not in _GOVERNANCE:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_GOVERNANCE",
            "message": "template_governance 必须为 legacy/review"})
    return v


def _insert_ignore_verb() -> str:
    from src.kernel.mysql_compat import get_db_backend
    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


_AUDIT_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|secret|password|bearer)\b(\s*[=:]\s*|\s+)([^\s,;&'\"]+)")


def _redact_audit_error(error) -> str:
    text = _AUDIT_SECRET_RE.sub(r"\1=***", str(error or ""))
    return text[:300]


_PROVIDER_VISIBILITY_VISIBLE = "visible"
_PROVIDER_VISIBILITY_HIDDEN = "hidden"
_PROVIDER_VISIBILITY_UNKNOWN = "unknown"


def _provider_visibility_in_admin(primary_cred: int = 0, worker_ids=(),
                                  *, provider_id: str = "",
                                  log_failure: bool = True
                                  ) -> "tuple[str, BaseException | None]":
    ids = []
    if primary_cred:
        ids.append(int(primary_cred))
    ids.extend(int(x) for x in (worker_ids or []) if x)
    if not ids:
        return _PROVIDER_VISIBILITY_VISIBLE, None
    try:
        from src.domains.contracts.runtime_credentials_contract import credential_scope_owner
        from src.domains.mgmt.template_policy import policy_for_scope
        if primary_cred:
            _primary = credential_scope_owner(int(primary_cred))
            if _primary is None:
                return _PROVIDER_VISIBILITY_VISIBLE, None
            if policy_for_scope(_primary[0]).admin_visible:
                return _PROVIDER_VISIBILITY_VISIBLE, None
        for cid in ids[1 if primary_cred else 0:]:
            info = credential_scope_owner(cid)
            if info and policy_for_scope(info[0]).admin_visible:
                return _PROVIDER_VISIBILITY_VISIBLE, None
    except Exception as exc:
        if log_failure:
            log.warning("admin provider visibility read failed provider=%s ids=%s error=%s: %s",
                        provider_id or "-", ids, type(exc).__name__,
                        _redact_audit_error(exc))
        return _PROVIDER_VISIBILITY_UNKNOWN, exc
    return _PROVIDER_VISIBILITY_HIDDEN, None


def _provider_visible_in_admin(primary_cred: int = 0, worker_ids=()) -> bool:
    state, _err = _provider_visibility_in_admin(
        primary_cred, worker_ids, log_failure=False)
    return state != _PROVIDER_VISIBILITY_HIDDEN


def _audit_provider_visibility_read_failed(provider_id: str, admin: "dict | None",
                                           error: BaseException) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit("admin_provider_visibility_read_failed",
                  user_id=str((admin or {}).get("id") or ""),
                  operator_id=str((admin or {}).get("id") or ""),
                  detail={"action": "admin_provider_visibility_read_failed",
                          "provider_id": str(provider_id),
                          "error_type": type(error).__name__,
                          "error": _redact_audit_error(error)})
    except Exception as exc:
        log.warning("admin provider visibility audit failed provider=%s: %s",
                    provider_id, exc)


def _require_global_provider(provider_id: str, *, admin: "dict | None" = None) -> None:
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as c:
        c.execute("SELECT runtime_credential_id FROM grape_t_sandbox_provider_config WHERE id=?",
                  (provider_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
        c.execute("SELECT credential_id FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                  (provider_id,))
        worker_ids = [x[0] for x in (c.fetchall() or [])]
    visibility, read_error = _provider_visibility_in_admin(
        int(row[0] or 0), worker_ids, provider_id=str(provider_id))
    if visibility == _PROVIDER_VISIBILITY_HIDDEN:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                          "message": "provider not found"})
    if visibility == _PROVIDER_VISIBILITY_UNKNOWN:
        _audit_provider_visibility_read_failed(
            provider_id, admin, read_error or RuntimeError("visibility read failed"))


def _template_engine_names(raw: str) -> list[str]:
    try:
        items = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []
    out = []
    for item in items:
        name = item.get("engine") if isinstance(item, dict) else item
        name = (name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _probe_executor_fields(provider_id: str, mode: str = "worker") -> dict:
    from src.domains.mgmt.admin.executor_precheck import (
        executor_public_fields,
        probe_executor_gate,
    )
    fields = executor_public_fields(probe_executor_gate(provider_id))
    fields["executor_mode"] = "worker"
    return fields


def _probe_executor_mode(provider_id: str) -> str:
    return "worker"


def _require_worker_executor(provider_id: str, *, error_code: str,
                             message: str = "") -> dict:
    from fastapi import HTTPException

    from src.domains.mgmt.admin.executor_precheck import probe_executor_gate
    try:
        return probe_executor_gate(provider_id)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        _code = str(detail.get("error_code") or "")
        if _code == "NO_MATCHING_CAPABILITY":
            raise
        raise HTTPException(status_code=409, detail={
            "code": error_code,
            "error_code": error_code,
            "error_group": "WORKER_OFFLINE",
            "http_status": 409,
            "executor_count": int(detail.get("executor_count") or 0),
            "executor_state": str(detail.get("executor_state") or "none"),
            "executor_mode": "worker",
            "message": message or str(detail.get("message")
                                      or "no online Worker for this provider"),
        }) from exc


def queue_devbox_validation(provider_id: str, credential_id: int = 0,
                            created_by: str = "") -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        log.error("devbox validation skipped: provider_id missing")
        return {"provider_id": "", "status": "", "job_id": "", "queued": False,
                "reason": "provider_id_required", "deduplicated": False}
    try:
        from src.domains.mgmt.public import requeue_provider_validation
        info = requeue_provider_validation(
            pid, int(credential_id or 0), created_by=str(created_by or "")) or {}
    except Exception as exc:
        log.error(f"devbox validation enqueue crashed provider={pid} "
                  f"cred={credential_id}: {exc}")
        return {"provider_id": pid, "status": "", "job_id": "", "queued": False,
                "reason": "enqueue_exception", "deduplicated": False,
                "error": str(exc)[:300]}
    if not info.get("queued"):
        log.error(f"devbox validation not queued provider={pid} "
                  f"cred={credential_id} reason={info.get('reason') or 'unknown'}")
    info.setdefault("provider_id", pid)
    return info
