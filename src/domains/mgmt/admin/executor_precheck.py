from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.env_values import env_int
from src.kernel.worker_job_contract import (
    ALL_JOB_TYPES,
    CAPABILITY_JOB_TYPES,
)

EXECUTOR_NONE = "none"
EXECUTOR_BUSY = "busy"
EXECUTOR_AVAILABLE = "available"
EXECUTOR_CAPABILITY_MISMATCH = "capability_mismatch"
EXECUTOR_UNKNOWN = "unknown"


WORKER_ONLINE = "online"
WORKER_OFFLINE = "offline"
WORKER_MISSING = "missing"
WORKER_UNKNOWN = "unknown"

LLM_CONFIGURED = "configured"
LLM_MISSING_SYSTEM = "missing_system"
LLM_MISSING_USER = "missing_user"
LLM_NOT_REQUIRED = "not_required"
LLM_UNKNOWN = "unknown"

EFFECTIVE_AVAILABLE = "available"
EFFECTIVE_BLOCKED_NO_LLM = "blocked_no_llm"
EFFECTIVE_BLOCKED_NO_WORKER = "blocked_no_worker"
EFFECTIVE_CAPABILITY_MISMATCH = "capability_mismatch"
EFFECTIVE_BLOCKED_PENDING_VALIDATION = "blocked_pending_validation"
EFFECTIVE_BLOCKED_INVALID_CREDENTIAL = "blocked_invalid_credential"
EFFECTIVE_UNKNOWN = "unknown"

REASON_LLM_NOT_CONFIGURED = "LLM_NOT_CONFIGURED"
REASON_NO_EXECUTOR = "NO_EXECUTOR"
REASON_NO_MATCHING_CAPABILITY = "NO_MATCHING_CAPABILITY"
REASON_EXECUTOR_UNKNOWN = "EXECUTOR_UNKNOWN"
REASON_CREDENTIAL_PENDING = "CREDENTIAL_VALIDATION_PENDING"
REASON_CREDENTIAL_INVALID = "CREDENTIAL_INVALID"

_REASON_TEXT = {
    REASON_LLM_NOT_CONFIGURED: ("system LLM is not configured; tasks for this provider "
                                "will queue until an admin configures a system credential"),
    REASON_NO_EXECUTOR: "no online Worker is bound to this provider",
    REASON_NO_MATCHING_CAPABILITY: "bound Worker(s) cannot handle this provider platform",
    REASON_EXECUTOR_UNKNOWN: ("executor state is unknown (runtime read failed); "
                              "the claim path stays authoritative"),
    REASON_CREDENTIAL_PENDING: ("provider credential validation is pending; a Worker "
                                "validate_credential job will run the read-only platform "
                                "probe (tasks stay queued)"),
    REASON_CREDENTIAL_INVALID: ("provider credential was rejected by the platform; the "
                                "provider stays disabled until the credential is fixed"),
}

PUBLIC_FIELDS = (
    "executor_count", "executor_state", "executor_last_seen", "executor_worker_name",
    "connection_status", "connection_checked_at", "connection_source",
)

WORKER_CAPABILITY_DOC = "docs/design/global-workers.md"
CAPABILITY_SOURCE_HEARTBEAT = "heartbeat"
CAPABILITY_SOURCE_UNKNOWN = "unknown"
CAPABILITY_STALE_HEARTBEAT_MULTIPLIER = 2

UPGRADE_OK = "ok"
UPGRADE_STALE = "stale"
UPGRADE_REQUIRED = "upgrade_required"
UPGRADE_UNKNOWN = "unknown"

_CONNECTION_JOB_TYPES = ("health", "observe")
_CONNECTION_FRESH_SEC_DEFAULT = 1800


def capability_stale_heartbeat_multiplier() -> int:
    return env_int("WORKER_CAPABILITY_STALE_HEARTBEATS",
                   CAPABILITY_STALE_HEARTBEAT_MULTIPLIER, minimum=1)


def executor_ttl_seconds() -> int:
    from src.kernel.worker_job_contract import worker_heartbeat_seconds
    return worker_heartbeat_seconds()


def connection_fresh_seconds() -> int:
    return env_int("PROBE_CONNECTION_FRESH_SEC",
                   _CONNECTION_FRESH_SEC_DEFAULT, minimum=60)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        s = str(raw).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError as _fe:
                    log.debug(f"worker last_seen: format {fmt} mismatch: {_fe}")
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def worker_supports_platform(worker: dict, platform: str) -> bool:
    declared = str((worker or {}).get("platform") or "").strip().lower()
    if not declared:
        return True
    return declared == str(platform or "").strip().lower()


def _worker_names(worker: dict) -> set[str]:
    cid = int((worker or {}).get("id") or 0)
    device = str((worker or {}).get("device_name") or "").strip()
    names = {
        str((worker or {}).get("name") or "").strip(),
        device,
        f"worker:{device}" if device else "",
        f"credential-{cid}" if cid else "",
    }
    return {n for n in names if n}


def _read_credentials() -> dict[int, dict]:
    from src.domains.contracts.runtime_credentials_contract import (
        list_runtime_credentials,
    )

    return {int(c.get("id") or 0): c for c in (list_runtime_credentials() or [])
            if int(c.get("id") or 0) > 0}


def _read_provider_rows(provider_ids: list[str], *, meta_prefetch=None,
                        bindings_prefetch=None) -> tuple[dict, dict, dict]:
    from src.kernel import db_registry

    meta: dict[str, dict] = {}
    bindings: dict[str, list[int]] = {}
    running: dict[str, list[str]] = {}
    conn_jobs: dict[str, dict] = {}
    ids = [str(x) for x in provider_ids if str(x or "")]
    if not ids:
        return meta, bindings, running, conn_jobs
    if meta_prefetch is not None:
        meta = {str(_k): dict(_v or {}) for _k, _v in (meta_prefetch or {}).items()}
    if bindings_prefetch is not None:
        bindings = {str(_k): [int(_x or 0) for _x in (_v or [])]
                    for _k, _v in (bindings_prefetch or {}).items()}
    ph = ",".join("?" * len(ids))
    now = _now()
    with db_registry.cursor_for("mgmt") as c:
        if meta_prefetch is None:
            try:
                c.execute("SELECT id, platform, runtime_credential_id "
                          "FROM grape_t_sandbox_provider_config WHERE id IN (" + ph + ")", tuple(ids))
                for pid, platform, primary in (c.fetchall() or []):
                    meta[str(pid)] = {"platform": str(platform or ""),
                                      "primary_credential_id": int(primary or 0)}
            except Exception as exc:
                log.warning(f"executor precheck: provider meta read failed: {exc}")
        if bindings_prefetch is None:
            try:
                c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                          "WHERE provider_id IN (" + ph + ")", tuple(ids))
                for pid, cid in (c.fetchall() or []):
                    bindings.setdefault(str(pid), []).append(int(cid or 0))
            except Exception as exc:
                raise RuntimeError(f"provider worker binding read failed: {exc}") from exc
        try:
            c.execute("SELECT provider_id, claimed_by, lease_until FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id IN (" + ph + ") AND status='running'", tuple(ids))
            for pid, claimed_by, lease_until in (c.fetchall() or []):
                lease = _parse_ts(lease_until)
                if lease is not None and lease < now:
                    continue
                running.setdefault(str(pid), []).append(str(claimed_by or ""))
        except Exception as exc:
            log.warning(f"executor precheck: running job read failed: {exc}")
        try:
            c.execute("SELECT provider_id, job_type, status, finished_at, updated_at "
                      "FROM grape_t_sandbox_worker_jobs WHERE provider_id IN (" + ph + ") "
                      "AND job_type IN ('health','observe') AND status IN ('succeeded','failed') "
                      "ORDER BY updated_at DESC", tuple(ids))
            for pid, job_type, status, finished_at, updated_at in (c.fetchall() or []):
                if str(pid) in conn_jobs:
                    continue
                conn_jobs[str(pid)] = {"job_type": str(job_type or ""),
                                       "status": str(status or ""),
                                       "finished_at": str(finished_at or ""),
                                       "updated_at": str(updated_at or "")}
        except Exception as exc:
            log.warning(f"executor precheck: connection job read failed: {exc}")
    return meta, bindings, running, conn_jobs


def _connection_state(job: dict | None) -> tuple[str, str]:
    if not job:
        return "unknown", ""
    checked_raw = str(job.get("finished_at") or job.get("updated_at") or "")
    ts = _parse_ts(checked_raw)
    if ts is None:
        return "unknown", ""
    age = (_now() - ts).total_seconds()
    if age > connection_fresh_seconds():
        return "stale", checked_raw
    return ("connected" if str(job.get("status") or "") == "succeeded" else "failed"), checked_raw


def _unknown_snapshot(platform: str = "", reason: str = "") -> dict:
    if reason:
        log.warning(f"executor precheck degraded to unknown: {reason}")
    return {
        "executor_count": 0,
        "executor_state": EXECUTOR_UNKNOWN,
        "executor_last_seen": "",
        "executor_worker_name": "",
        "executor_platform": str(platform or ""),
        "executor_bound_count": 0,
        "connection_status": "unknown",
        "connection_checked_at": "",
        "connection_source": "worker",
    }


def provider_executor_snapshots(provider_ids, *, creds=None, meta=None,
                                bindings=None) -> dict[str, dict]:
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    out: dict[str, dict] = {pid: _unknown_snapshot() for pid in ids}
    if not ids:
        return out
    try:
        _creds = creds if creds is not None else _read_credentials()
        _meta, _bindings, running, conn_jobs = _read_provider_rows(
            ids, meta_prefetch=meta, bindings_prefetch=bindings)
    except Exception as exc:
        for pid in ids:
            out[pid] = _unknown_snapshot(reason=str(exc))
        return out
    ttl = executor_ttl_seconds()
    now = _now()
    for pid in ids:
        pinfo = _meta.get(pid) or {}
        platform = str(pinfo.get("platform") or "")
        bound: list[int] = list(_bindings.get(pid) or [])
        primary = int(pinfo.get("primary_credential_id") or 0)
        if primary and primary not in bound:
            bound.append(primary)
        active: list[dict] = []
        fresh: list[dict] = []
        for cid in bound:
            cred = _creds.get(int(cid))
            if not cred:
                continue
            if str(cred.get("status") or "active").strip().lower() not in ("active", "online"):
                continue
            active.append(cred)
            seen = _parse_ts(cred.get("last_seen_at"))
            if seen is not None and (now - seen) <= timedelta(seconds=ttl):
                fresh.append(cred)
        matched = [c for c in fresh if worker_supports_platform(c, platform)]
        running_names = {n for n in (running.get(pid) or []) if n}
        matched_busy = bool(matched) and all(
            bool(_worker_names(c) & running_names) for c in matched)
        if not fresh:
            state = EXECUTOR_NONE
        elif not matched:
            state = EXECUTOR_CAPABILITY_MISMATCH
        elif running_names or matched_busy:
            state = EXECUTOR_BUSY
        else:
            state = EXECUTOR_AVAILABLE
        pool = matched or fresh
        if pool:
            chosen = max(pool, key=lambda c: _parse_ts(c.get("last_seen_at")) or datetime.min.replace(
                tzinfo=timezone.utc))
        else:
            chosen = {}
        conn_status, conn_at = _connection_state(conn_jobs.get(pid))
        out[pid] = {
            "executor_count": len(fresh),
            "executor_state": state,
            "executor_last_seen": str((chosen or {}).get("last_seen_at") or ""),
            "executor_worker_name": str((chosen or {}).get("name") or ""),
            "executor_platform": platform,
            "executor_bound_count": len(active),
            "connection_status": conn_status,
            "connection_checked_at": conn_at,
            "connection_source": "worker",
        }
    return out


def executor_public_fields(snap: dict | None) -> dict:
    s = snap if isinstance(snap, dict) else {}
    try:
        count = int(s.get("executor_count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "executor_count": count,
        "executor_state": str(s.get("executor_state") or EXECUTOR_UNKNOWN),
        "executor_last_seen": str(s.get("executor_last_seen") or ""),
        "executor_worker_name": str(s.get("executor_worker_name") or ""),
        "connection_status": str(s.get("connection_status") or "unknown"),
        "connection_checked_at": str(s.get("connection_checked_at") or ""),
        "connection_source": "worker",
    }


def probe_executor_gate(provider_id: str) -> dict:
    pid = str(provider_id or "")
    snap = (provider_executor_snapshots([pid]) or {}).get(pid) or _unknown_snapshot()
    state = str(snap.get("executor_state") or EXECUTOR_UNKNOWN)
    platform = str(snap.get("executor_platform") or "")
    if state == EXECUTOR_NONE:
        raise HTTPException(status_code=409, detail={
            "code": "NO_PROBE_EXECUTOR",
            "error_code": "NO_PROBE_EXECUTOR",
            "error_group": "WORKER_OFFLINE",
            "http_status": 409,
            "executor_count": 0,
            "executor_state": state,
            "message": "no executable Worker bound to this provider "
                       "(no binding, or bound Worker not active / last_seen outside TTL)",
        })
    if state == EXECUTOR_CAPABILITY_MISMATCH:
        raise HTTPException(status_code=409, detail={
            "code": "NO_MATCHING_CAPABILITY",
            "error_code": "NO_MATCHING_CAPABILITY",
            "http_status": 409,
            "executor_count": int(snap.get("executor_count") or 0),
            "executor_state": state,
            "message": f"bound Worker(s) do not support platform '{platform or '-'}'",
        })
    return snap


def _provider_llm_inputs(provider_ids: list[str], *, prefetch=None) -> dict[str, dict]:
    from src.kernel import db_registry

    out: dict[str, dict] = {}
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    if not ids:
        return out
    if prefetch is not None:
        return {pid: dict(prefetch.get(pid) or {}) for pid in ids}
    ph = ",".join("?" * len(ids))
    primaries: dict[str, int] = {}
    workers: dict[str, list[int]] = {}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  "WHERE id IN (" + ph + ")", tuple(ids))
        for pid, primary in (c.fetchall() or []):
            primaries[str(pid)] = int(primary or 0)
            out.setdefault(str(pid), {})["primary_credential_id"] = int(primary or 0)
        c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id IN (" + ph + ")", tuple(ids))
        for pid, cid in (c.fetchall() or []):
            workers.setdefault(str(pid), []).append(int(cid or 0))
        c.execute("SELECT provider_id, engines FROM grape_t_sandbox_templates "
                  "WHERE provider_id IN (" + ph + ")", tuple(ids))
        for pid, raw in (c.fetchall() or []):
            from src.domains.mgmt.admin.global_workers_support import (
                _template_engine_names,
            )
            out.setdefault(str(pid), {})["engine_types"] = _template_engine_names(raw)
    from src.domains.contracts.runtime_credentials_contract import (
        credential_scope_owners,
    )

    scope_ids = set()
    for pid in ids:
        info = out.setdefault(pid, {})
        primary = int(info.get("primary_credential_id") or primaries.get(pid, 0) or 0)
        info.setdefault("primary_credential_id", primary)
        cids = [primary] if primary else []
        cids.extend(int(x) for x in (workers.get(pid) or []) if int(x or 0) > 0)
        info["_scope_ids"] = cids[:8]
        scope_ids.update(cids[:8])
    scopes = {}
    try:
        scopes = credential_scope_owners(sorted(scope_ids)) if scope_ids else {}
    except Exception as exc:
        log.debug(f"provider llm scope read failed ids={sorted(scope_ids)[:20]}: {exc}")
    for pid in ids:
        info = out.setdefault(pid, {})
        scope = ""
        for cid in (info.pop("_scope_ids", None) or []):
            own = scopes.get(int(cid))
            if own and str(own[0] or "").strip():
                scope = str(own[0] or "").strip()
                break
        info.setdefault("primary_credential_id", primaries.get(pid, 0))
        info.setdefault("engine_types", [])
        info["scope"] = scope
    return out


def _system_llm_configured(engine_types: list[str], configured=None) -> bool:
    if configured is not None:
        _have = {str(x or "").strip() for x in configured if str(x or "").strip()}
        return bool(any(str(et or "").strip() in _have for et in (engine_types or []))
                    or "common" in _have)
    from src.domains.mgmt.public import system_llm_credential_row

    for et in (engine_types or []):
        name = str(et or "").strip()
        if name and system_llm_credential_row(name):
            return True
    return bool(system_llm_credential_row("common"))


def llm_state_for_provider(info: dict, system_ok: bool) -> str:
    scope = str((info or {}).get("scope") or "").strip()
    if system_ok:
        return LLM_CONFIGURED
    if scope == "user":
        return LLM_MISSING_USER
    if scope in ("global", "repo") or int((info or {}).get("primary_credential_id") or 0):
        return LLM_MISSING_SYSTEM
    return LLM_MISSING_SYSTEM


def effective_state_for(executor_state: str, llm_state: str,
                        validation_state: str = "") -> tuple[str, str]:
    _vst = str(validation_state or "").strip().lower()
    if _vst in ("pending", "validating"):
        return EFFECTIVE_BLOCKED_PENDING_VALIDATION, REASON_CREDENTIAL_PENDING
    if _vst == "invalid":
        return EFFECTIVE_BLOCKED_INVALID_CREDENTIAL, REASON_CREDENTIAL_INVALID
    st = str(executor_state or EXECUTOR_UNKNOWN)
    if st == EXECUTOR_UNKNOWN:
        return EFFECTIVE_UNKNOWN, REASON_EXECUTOR_UNKNOWN
    if st == EXECUTOR_NONE:
        return EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR
    if st == EXECUTOR_CAPABILITY_MISMATCH:
        return EFFECTIVE_CAPABILITY_MISMATCH, REASON_NO_MATCHING_CAPABILITY
    if llm_state == LLM_MISSING_SYSTEM:
        return EFFECTIVE_BLOCKED_NO_LLM, REASON_LLM_NOT_CONFIGURED
    return EFFECTIVE_AVAILABLE, ""


def _worker_state(executor_state: str, executor_count: int) -> str:
    if str(executor_state or EXECUTOR_UNKNOWN) == EXECUTOR_UNKNOWN:
        return WORKER_UNKNOWN
    return WORKER_ONLINE if int(executor_count or 0) > 0 else WORKER_OFFLINE


def worker_row_status_fields(credential: dict | None, *, platform: str = "",
                             runtime_ok: bool = True,
                             validation_status: str = "",
                             now: datetime | None = None) -> dict:
    def _out(worker_state: str, executor_state: str, available: bool,
             effective_state: str, reason: str) -> dict:
        return {"worker_state": worker_state, "executor_state": executor_state,
                "worker_available": bool(available), "effective_state": effective_state,
                "reason": reason, "reason_text": _REASON_TEXT.get(reason, "")}

    if not runtime_ok:
        return _out(WORKER_UNKNOWN, EXECUTOR_UNKNOWN, False,
                    EFFECTIVE_UNKNOWN, REASON_EXECUTOR_UNKNOWN)
    if credential is None:
        return _out(WORKER_MISSING, EXECUTOR_NONE, False,
                    EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR)
    status = str(credential.get("status") or "active").strip().lower()
    seen = _parse_ts(credential.get("last_seen_at"))
    fresh = seen is not None and (
        (now or _now()) - seen) <= timedelta(seconds=executor_ttl_seconds())
    if status not in ("active", "online") or not fresh:
        return _out(WORKER_OFFLINE, EXECUTOR_NONE, False,
                    EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR)
    if not worker_supports_platform(credential, platform):
        return _out(WORKER_ONLINE, EXECUTOR_CAPABILITY_MISMATCH, False,
                    EFFECTIVE_CAPABILITY_MISMATCH, REASON_NO_MATCHING_CAPABILITY)
    vst = str(validation_status or "").strip().lower()
    if vst in ("pending", "validating"):
        return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True,
                    EFFECTIVE_BLOCKED_PENDING_VALIDATION, REASON_CREDENTIAL_PENDING)
    if vst == "invalid":
        return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True,
                    EFFECTIVE_BLOCKED_INVALID_CREDENTIAL, REASON_CREDENTIAL_INVALID)
    return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True, EFFECTIVE_AVAILABLE, "")


def _empty_status(reason: str = REASON_EXECUTOR_UNKNOWN) -> dict:
    return {
        "worker_state": WORKER_UNKNOWN,
        "executor_state": EXECUTOR_UNKNOWN,
        "llm_state": LLM_UNKNOWN,
        "llm_configured": False,
        "effective_state": EFFECTIVE_UNKNOWN,
        "worker_available": False,
        "reason": reason,
        "reason_text": _REASON_TEXT.get(reason, ""),
        "validation_status": "",
        "validation_error": "",
        "validated_at": "",
    }


def provider_status_fields(provider_ids, exec_snaps: dict | None = None, *,
                           llm_inputs: dict | None = None,
                           validations: dict | None = None,
                           system_llm_engines=None) -> dict[str, dict]:
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    out: dict[str, dict] = {pid: _empty_status() for pid in ids}
    if not ids:
        return out
    try:
        snaps = exec_snaps if exec_snaps is not None else provider_executor_snapshots(ids)
        inputs = (_provider_llm_inputs(ids, prefetch=llm_inputs)
                  if llm_inputs is not None else _provider_llm_inputs(ids))
        if validations is not None:
            _validations = validations
        else:
            from src.domains.mgmt.provider_validation import read_states
            _validations = read_states(ids)
        validations = _validations
    except Exception as exc:
        log.warning(f"provider status derivation failed: {exc}")
        return out
    for pid in ids:
        snap = (snaps or {}).get(pid) or {}
        info = inputs.get(pid) or {}
        _val = (validations or {}).get(pid) or {}
        exec_state = str(snap.get("executor_state") or EXECUTOR_UNKNOWN)
        count = int(snap.get("executor_count") or 0)
        if exec_state == EXECUTOR_UNKNOWN:
            _vst_u = str(_val.get("validation_status") or "")
            _eff_u, _reason_u = effective_state_for(
                EXECUTOR_UNKNOWN, LLM_UNKNOWN, _vst_u)
            out[pid] = _empty_status(_reason_u)
            out[pid]["executor_state"] = EXECUTOR_UNKNOWN
            out[pid]["effective_state"] = _eff_u
            out[pid]["validation_status"] = _vst_u
            out[pid]["validation_error"] = str(_val.get("validation_error") or "")
            out[pid]["validated_at"] = str(_val.get("validated_at") or "")
            continue
        try:
            system_ok = _system_llm_configured(info.get("engine_types") or [],
                                              system_llm_engines)
        except Exception as exc:
            log.warning(f"system llm check failed provider={pid}: {exc}")
            out[pid] = _empty_status()
            out[pid]["executor_state"] = exec_state
            continue
        llm_state = llm_state_for_provider(info, system_ok)
        effective, reason = effective_state_for(
            exec_state, llm_state, str(_val.get("validation_status") or ""))
        out[pid] = {
            "worker_state": _worker_state(exec_state, count),
            "executor_state": exec_state,
            "llm_state": llm_state,
            "llm_configured": llm_state in (LLM_CONFIGURED, LLM_NOT_REQUIRED),
            "effective_state": effective,
            "worker_available": exec_state in (EXECUTOR_AVAILABLE, EXECUTOR_BUSY),
            "reason": reason,
            "reason_text": _REASON_TEXT.get(reason, ""),
            "validation_status": str(_val.get("validation_status") or ""),
            "validation_error": str(_val.get("validation_error") or ""),
            "validated_at": str(_val.get("validated_at") or ""),
        }
    return out


def worker_expected_version() -> str:
    override = str(os.environ.get("WORKER_CAPABILITY_BASELINE_VERSION") or "").strip()
    if override:
        return _normalize_version(override)
    try:
        from src.kernel.worker_package import (
            normalize_worker_version,
            published_worker_version,
        )
        return normalize_worker_version(published_worker_version() or "")
    except Exception as exc:
        log.warning(f"worker capability baseline version read failed: {exc}")
        return ""


def _normalize_version(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        from src.kernel.worker_package import normalize_worker_version
        return normalize_worker_version(text)
    except Exception:
        return text[:64]


def _ordered_job_types(types) -> list[str]:
    wanted = {str(t or "").strip().lower() for t in (types or []) if str(t or "").strip()}
    return [t for t in ALL_JOB_TYPES if t in wanted]


def _read_worker_capability_rows(credential_ids) -> dict[int, dict]:
    from src.kernel import db_registry

    ids = sorted({int(x) for x in (credential_ids or []) if int(x or 0) > 0})
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    try:
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT credential_id, worker_version, supported_job_types, "
                      "capabilities_updated_at FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id IN (" + ph + ")", tuple(ids))
            rows = c.fetchall() or []
    except Exception as exc:
        log.warning(f"worker capability snapshot read failed: {exc}")
        return {}
    out: dict[int, dict] = {}
    for cid, version, raw_types, updated_at in rows:
        cid = int(cid or 0)
        if cid <= 0:
            continue
        out[cid] = {"worker_version": str(version or ""),
                    "supported_job_types": str(raw_types or ""),
                    "capabilities_updated_at": str(updated_at or "")}
    return out


def _declared_job_types(raw: Any) -> list[str] | None:
    try:
        declared = json.loads(str(raw or "").strip() or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(declared, list):
        return None
    return _ordered_job_types(declared)


def _capabilities_fresh(updated_at: Any) -> bool:
    seen = _parse_ts(updated_at)
    if seen is None:
        return False
    window = capability_stale_heartbeat_multiplier() * executor_ttl_seconds()
    return (_now() - seen) <= timedelta(seconds=window)


def _upgrade_hint(expected_version: str) -> dict:
    return {
        "expected_version": expected_version,
        "min_version": expected_version,
        "doc": WORKER_CAPABILITY_DOC,
        "reason": "capability_negotiation",
    }


def _worker_capability_row(worker: dict, snapshot: dict | None, expected_version: str) -> dict:
    snap = snapshot or {}
    version = _normalize_version(snap.get("worker_version"))
    declared = _declared_job_types(snap.get("supported_job_types"))
    stale = bool(version and expected_version and version != expected_version)
    if not version or not declared or not _capabilities_fresh(
            snap.get("capabilities_updated_at")):
        supported, missing, required = None, None, None
        state = UPGRADE_UNKNOWN
        source = CAPABILITY_SOURCE_UNKNOWN
        declared_out: list[str] = []
    else:
        supported = list(declared)
        missing = [t for t in CAPABILITY_JOB_TYPES if t not in set(supported)]
        required = bool(missing)
        state = UPGRADE_REQUIRED if required else (
            UPGRADE_STALE if stale else UPGRADE_OK)
        source = CAPABILITY_SOURCE_HEARTBEAT
        declared_out = _ordered_job_types(supported)
    return {
        "worker_version": version,
        "worker_version_stale": stale,
        "supported_job_types": supported,
        "missing_job_types": missing,
        "upgrade_required": required,
        "upgrade_state": state,
        "capability_source": source,
        "capability_evidence": {
            "declared_job_types": declared_out,
            "capabilities_updated_at": str(snap.get("capabilities_updated_at") or ""),
            "expected_version": expected_version,
        },
        "upgrade_hint": _upgrade_hint(expected_version),
    }


def _empty_worker_capability_fields() -> dict:
    return {
        "worker_version": "",
        "worker_version_stale": False,
        "supported_job_types": None,
        "missing_job_types": None,
        "upgrade_required": None,
        "upgrade_state": UPGRADE_UNKNOWN,
        "capability_source": CAPABILITY_SOURCE_UNKNOWN,
        "capability_evidence": {
            "declared_job_types": [], "capabilities_updated_at": "", "expected_version": "",
        },
        "upgrade_hint": _upgrade_hint(""),
    }


def worker_capability_fields(workers) -> dict[int, dict]:
    rows = [w for w in (workers or []) if isinstance(w, dict)]
    cids = [int(w.get("credential_id") or 0) for w in rows]
    snapshots = _read_worker_capability_rows(cids)
    expected = worker_expected_version()
    out: dict[int, dict] = {}
    for worker in rows:
        cid = int(worker.get("credential_id") or 0)
        if cid <= 0:
            continue
        out[cid] = _worker_capability_row(worker, snapshots.get(cid), expected)
    return out


def _no_worker_provider_capability() -> dict:
    return {
        "worker_version": "",
        "worker_versions": [],
        "worker_version_stale": False,
        "supported_job_types": [],
        "missing_job_types": [],
        "upgrade_required": False,
        "upgrade_state": "no_worker",
        "upgrade_required_count": 0,
        "capability_source": CAPABILITY_SOURCE_UNKNOWN,
        "upgrade_hint": _upgrade_hint(worker_expected_version()),
    }


def provider_capability_fields(workers) -> dict:
    ws = [w for w in (workers or []) if isinstance(w, dict)]
    if not ws:
        return _no_worker_provider_capability()
    expected = worker_expected_version()
    known = [w for w in ws if w.get("supported_job_types") is not None]
    union: set[str] = set()
    for w in known:
        union |= set(w.get("supported_job_types") or [])
    all_caps_covered = all(t in union for t in CAPABILITY_JOB_TYPES)
    unknown_count = sum(1 for w in ws if w.get("upgrade_state") == UPGRADE_UNKNOWN)
    upgrade_count = sum(1 for w in ws if w.get("upgrade_required") is True)
    stale = any(bool(w.get("worker_version_stale")) for w in ws)
    primary = next((w for w in ws if str(w.get("role") or "") == "primary"), ws[0])
    versions = [{"credential_id": int(w.get("credential_id") or 0),
                 "worker_version": str(w.get("worker_version") or "")} for w in ws]
    if upgrade_count:
        state = UPGRADE_REQUIRED
    elif unknown_count and not all_caps_covered or not known:
        state = UPGRADE_UNKNOWN
    elif stale:
        state = UPGRADE_STALE
    else:
        state = UPGRADE_OK
    if all_caps_covered:
        missing: list[str] | None = []
    elif any(w.get("missing_job_types") is None for w in ws):
        missing = None
    else:
        missing = [t for t in CAPABILITY_JOB_TYPES if t not in union]
    return {
        "worker_version": str((primary or {}).get("worker_version") or ""),
        "worker_versions": versions,
        "worker_version_stale": stale,
        "supported_job_types": _ordered_job_types(union) if union else None,
        "missing_job_types": missing,
        "upgrade_required": bool(upgrade_count),
        "upgrade_state": state,
        "upgrade_required_count": upgrade_count,
        "capability_source": (
            CAPABILITY_SOURCE_HEARTBEAT if known else CAPABILITY_SOURCE_UNKNOWN),
        "upgrade_hint": _upgrade_hint(expected),
    }
