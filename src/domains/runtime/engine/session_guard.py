from __future__ import annotations

import os
import re
import shutil
from datetime import datetime, timedelta, timezone

from src.kernel.config import log

ENGINE_UNREACHABLE = "ENGINE_UNREACHABLE"
SESSION_CREATE_BLOCKED = "SESSION_CREATE_BLOCKED"
ENGINE_MISCONFIGURED = "ENGINE_MISCONFIGURED"

SESSION_STAGE = "session/new"

# ===== 默认阈值（调用期读 env，运行期可调）=====
# 五源说明（B2）：本组阈值是 2026-11 会话熔断事故复盘的取值，域内可 env 覆盖；
# 实测已覆盖「连续超时 → 熔断」链路（tests/runtime 的 session_guard 用例逐阈值构造），
# 生产分布（各引擎超时率 / 恢复时长）尚未取到 → 标注为待决策，不做静默定值：
# · STREAK=3：单次超时多为引擎冷启动抖动，两次仍可能同源；三次即稳定不可用。
# · CIRCUIT=600s：覆盖一次引擎重启 + 探活的最坏耗时（心跳周期 15s × 多轮探测）。
# · COOLDOWN=60s：保证重试能换到另一个引擎（本地引擎池轮转周期 < 60s）。
# · MAX_RETRY=1：只换一次引擎；再失败按熔断处理，避免整轮任务串行拖长。
# · MISCONFIG=3600s：配置类错误需人工重新注册，1h 内不反复撞击。
# <undecided: 各引擎超时率与熔断后恢复时长 P50/P95 实测>
_DEFAULT_STREAK = 3
_DEFAULT_CIRCUIT_SECONDS = 600
_DEFAULT_RETRY_COOLDOWN = 60
_DEFAULT_MAX_RETRY = 1
_DEFAULT_MISCONFIG_SECONDS = 3600


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def session_timeout_streak_threshold() -> int:
    return _env_int("RUNTIME_SESSION_TIMEOUT_STREAK", _DEFAULT_STREAK)


def session_circuit_seconds() -> int:
    return _env_int("RUNTIME_SESSION_CIRCUIT_SECONDS", _DEFAULT_CIRCUIT_SECONDS)


def session_retry_cooldown_seconds() -> int:
    return _env_int("RUNTIME_SESSION_RETRY_COOLDOWN", _DEFAULT_RETRY_COOLDOWN)


def session_max_retry() -> int:
    return _env_int("RUNTIME_SESSION_MAX_RETRY", _DEFAULT_MAX_RETRY, minimum=0)


def misconfig_circuit_seconds() -> int:
    return _env_int("RUNTIME_SESSION_MISCONFIG_SECONDS", _DEFAULT_MISCONFIG_SECONDS)



_MISCONFIG_RE = re.compile(r"no\s+llm\s+provider", re.I)
_SESSION_SIGNAL_RE = re.compile(
    r"(session/new|session/resume|session\s+failed|initialize\s+failed|"
    r"acp\s+initialize|acp\s+probe|llm\s+provider)",
    re.I)
# 握手期（initialize）失败：引擎根本没能建立 ACP 会话 → 不可达（#416/#1487 口径）。
_INIT_RE = re.compile(r"initialize", re.I)
_TIMEOUT_RE = re.compile(
    r"(session/new|session/resume)[\s\S]{0,40}timeout"
    r"|session\s+failed:[\s\S]{0,80}timeout"
    r"|timeout\s+after\s+\d+(?:\.\d+)?s", re.I)
_UNREACHABLE_RE = re.compile(
    r"(write\s+(?:session/new|initialize)"
    r"|connection\s+(?:refused|reset|closed|aborted)"
    r"|broken\s+pipe|no\s+such\s+file|not\s+found\s+in\s+path"
    r"|spawn\s+failed|engine\s+startup\s+failed|failed\s+to\s+start\s+(?:the\s+)?engine"
    r"|\bEOF\b)", re.I)


def classify_session_failure(text) -> dict | None:
    s = str(text or "").strip()
    if not s:
        return None
    if _MISCONFIG_RE.search(s):
        return {"error_code": ENGINE_MISCONFIGURED, "stage": SESSION_STAGE,
                "reason": s[:500]}
    if not _SESSION_SIGNAL_RE.search(s):
        return None
    if _INIT_RE.search(s) and not re.search(r"session/(?:new|resume)", s, re.I):
        return {"error_code": ENGINE_UNREACHABLE, "stage": "initialize",
                "reason": s[:500]}
    if _TIMEOUT_RE.search(s):
        return {"error_code": SESSION_CREATE_BLOCKED, "stage": SESSION_STAGE,
                "reason": s[:500]}
    if _UNREACHABLE_RE.search(s):
        return {"error_code": ENGINE_UNREACHABLE, "stage": SESSION_STAGE,
                "reason": s[:500]}
    return {"error_code": SESSION_CREATE_BLOCKED, "stage": SESSION_STAGE,
            "reason": s[:500]}


def format_session_error(method: str, err) -> str:
    cls = classify_session_failure(f"{method} {err}") or {}
    code = cls.get("error_code") or SESSION_CREATE_BLOCKED
    return f"{method} failed: {err} [{code}]"



def probe_disk_avail_bytes(path: str = "/") -> int | None:
    try:
        return int(shutil.disk_usage(path).free)
    except Exception:
        return None


def _db():
    from src.kernel.owner_db import owner_db
    return owner_db("runtime")


def _lock():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        return db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db_lock
    return db_lock


def probe_queue_depth(runtime_id: int) -> int | None:
    if not runtime_id:
        return None
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? "
                "AND status IN ('queued','running')", (int(runtime_id),)).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as e:
        log.debug(f"session_guard: queue depth probe failed (runtime={runtime_id}): {e}")
        return None


def failure_payload(runtime_id, engine_name: str = "", cls: dict | None = None) -> dict:
    cls = cls or {}
    rid = int(runtime_id or 0) or None
    return {
        "error_code": cls.get("error_code") or SESSION_CREATE_BLOCKED,
        "stage": cls.get("stage") or SESSION_STAGE,
        "engine_id": rid,
        "engine": (engine_name or "").strip(),
        "queue_depth": probe_queue_depth(rid) if rid else None,
        "disk_avail_bytes": probe_disk_avail_bytes(),
        "reason": str(cls.get("reason") or "")[:500],
        "at": datetime.now(timezone.utc).isoformat(),
    }


# ===== 熔断状态（agent_runtimes.session_* / llm_provider_*）=====

_SESSION_COLUMNS = (
    "session_fail_streak", "session_fail_total", "session_circuit_until",
    "session_circuit_half_open", "session_last_error_code",
    "session_last_failure_at", "session_last_success_at",
)


def _runtime_name(runtime_id: int) -> str:
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT name FROM agent_runtimes WHERE id=?", (int(runtime_id),)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


_SESSION_COLS = (
    "COALESCE(session_fail_streak,0), COALESCE(session_fail_total,0), "
    "COALESCE(session_circuit_until,''), COALESCE(session_circuit_half_open,0), "
    "COALESCE(session_last_error_code,''), COALESCE(session_last_failure_at,''), "
    "COALESCE(session_last_success_at,''), COALESCE(llm_provider_ok,1), "
    "COALESCE(llm_provider_reason,''), COALESCE(credential_circuit_open,0), "
    "COALESCE(credential_circuit_opened_at,''), COALESCE(credential_circuit_closed_at,'')"
)


def _session_row(c, runtime_id: int):
    try:
        return c.execute(
            "SELECT " + _SESSION_COLS +
            " FROM agent_runtimes WHERE id=?", (int(runtime_id),)).fetchone()
    except Exception as e:
        log.debug(f"session_guard: session row read skipped (runtime={runtime_id}): {e}")
        return None


def _ts(value):
    from src.domains.runtime.engine.health import parse_dt
    return parse_dt(value)


def session_eligible(until: str, half, llm_ok, now: float | None = None,
                     active=None) -> bool:
    if llm_ok is not None and int(llm_ok or 0) == 0:
        return False
    if not until:
        return True
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    until_ts = _ts(until)
    if until_ts is None:
        return True
    if until_ts > now_ts:
        return False
    if int(half or 0) == 0:
        return True
    if active is None:
        return False
    return int(active or 0) == 0


def _active_task_count(c, runtime_id: int) -> int | None:
    try:
        row = c.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? "
            "AND status IN ('dispatched','running')", (int(runtime_id),)).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as e:
        log.debug(f"session_guard: active task probe skipped (runtime={runtime_id}): {e}")
        return None


def _release_half_open(c, runtime_id: int, reason: str, detail: dict | None = None) -> None:
    rid = int(runtime_id or 0)
    if not rid:
        return
    c.execute("UPDATE agent_runtimes SET session_circuit_half_open=0 WHERE id=?", (rid,))
    log.warning(f"ENGINE_SESSION_PROBE_RELEASED: runtime_id={rid} engine="
                f"{_runtime_name(rid) or '-'} reason={reason} "
                f"(stale half-open placeholder cleared, engine back in claim pool)")
    _audit(c, rid, "", "session_probe_released",
           dict(detail or {}, reason=reason))


def _claim_allowed_cursor(c, runtime_id: int, row, now: float | None = None):
    rid = int(runtime_id or 0)
    if not row:
        return True, False
    _streak, _total, until, half, _code, _fat, _sat, llm_ok, _lpreason, *_cred = row
    if session_eligible(until, half, llm_ok, now):
        return True, False
    if int(half or 0) == 0:
        return False, False
    if not session_eligible(until, 0, llm_ok, now):
        return False, False
    active = _active_task_count(c, rid)
    if active is None or active > 0:
        return False, False
    _release_half_open(c, rid, "orphaned_probe_no_active_task",
                       {"session_circuit_half_open": int(half or 0)})
    return True, True


def session_claim_allowed(runtime_id: int, now: float | None = None, cursor=None) -> bool:
    rid = int(runtime_id or 0)
    if not rid:
        return True
    if cursor is not None:
        try:
            row = _session_row(cursor, rid)
        except Exception:
            return True
        ok, _released = _claim_allowed_cursor(cursor, rid, row, now)
        return ok
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            row = _session_row(c, rid)
            ok, released = _claim_allowed_cursor(c, rid, row, now)
            if released:
                d.commit()
        return ok
    except Exception:
        return True


def _circuit_open_now(until: str, streak, code: str = "", now: float | None = None) -> bool:
    if not until:
        return False
    ts = _ts(until)
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    if ts is None or ts <= now_ts:
        return False
    if (code or "") == ENGINE_MISCONFIGURED:
        return True
    return int(streak or 0) >= session_timeout_streak_threshold()


def session_circuit_open(runtime_id: int, now: float | None = None) -> bool:
    rid = int(runtime_id or 0)
    if not rid:
        return False
    try:
        with _lock():
            row = _session_row(_db().cursor(), rid)
    except Exception:
        return False
    if not row:
        return False
    streak, _total, until, _half, code = row[0], row[1], row[2], row[3], row[4]
    return _circuit_open_now(until, streak, code, now)


_SESSION_DEFAULT = {
    "session_timeout_streak": 0,
    "session_failure_total": 0,
    "session_circuit_open": False,
    "session_circuit_until": "",
    "session_circuit_half_open": False,
    "session_last_error_code": "",
    "session_last_failure_at": "",
    "session_last_success_at": "",
    "llm_provider_ok": True,
    "llm_provider_reason": "",
    "credential_circuit_open": False,
    "credential_circuit_opened_at": "",
    "credential_circuit_closed_at": "",
}


def _session_payload(row) -> dict:
    """Issue #6864：单行与批量共用同一转换口径，禁止两处各写一份（口径会漂）。"""
    (streak, total, until, half, code, fat, sat, llm_ok, lpreason,
     cred_open, cred_opened, cred_closed) = row
    return {
        "session_timeout_streak": int(streak or 0),
        "session_failure_total": int(total or 0),
        "session_circuit_open": _circuit_open_now(until, streak, code),
        "session_circuit_until": until or "",
        "session_circuit_half_open": bool(int(half or 0)),
        "session_last_error_code": code or "",
        "session_last_failure_at": fat or "",
        "session_last_success_at": sat or "",
        "llm_provider_ok": bool(int(llm_ok if llm_ok is not None else 1)),
        "llm_provider_reason": lpreason or "",
        "credential_circuit_open": bool(int(cred_open or 0)),
        "credential_circuit_opened_at": cred_opened or "",
        "credential_circuit_closed_at": cred_closed or "",
    }


def session_state(runtime_id: int) -> dict:
    rid = int(runtime_id or 0)
    if not rid:
        return dict(_SESSION_DEFAULT)
    try:
        with _lock():
            row = _session_row(_db().cursor(), rid)
    except Exception:
        return dict(_SESSION_DEFAULT)
    if not row:
        return dict(_SESSION_DEFAULT)
    return _session_payload(row)


def normalize_runtime_ids(runtime_ids) -> list[int]:
    """把调用方给的 id 列表归一成去重后的正整数序列（单条/批量/读档路径同口径）。

    字符串 id 不归一会让 dict 键（int）与查询入参失配，批量入口静默全未命中并逐台回落，
    刚消除的读放大原样回归（架构审查 CS1-14）。
    """
    ids = []
    seen = set()
    for rid in runtime_ids or []:
        try:
            rid = int(rid or 0)
        except (TypeError, ValueError):
            continue
        if rid and rid not in seen:
            seen.add(rid)
            ids.append(rid)
    return ids


def session_states(runtime_ids) -> dict:
    """Issue #6864：批量 session 态（一次 IN 查询），供列表页一次性取。

    引擎列表逐台调 session_state 会把 N 次读 agent_runtimes 全排进全局
    db_lock（实测 340 台 → 340 次/请求）。批量失败或某 id 无行时不给该 id，
    调用方回落 session_state —— 返回口径与单条完全一致（共用 _session_payload）。
    """
    ids = normalize_runtime_ids(runtime_ids)
    out = {}
    if not ids:
        return out
    try:
        with _lock():
            marks = ",".join("?" * len(ids))
            rows = _db().cursor().execute(
                "SELECT id, " + _SESSION_COLS +
                " FROM agent_runtimes WHERE id IN (" + marks + ")", tuple(ids)).fetchall()
    except Exception as e:  # noqa: BLE001 - 观测字段缺失不得阻断列表主链路
        log.warning(f"session_guard: session rows bulk read failed for {len(ids)} ids: {e}")
        return out
    _bad = 0
    for row in rows or []:
        try:
            # 整段 row[1:] 交给 _session_payload：列集增删随之自动对齐，不写死列数下标
            out[int(row[0])] = _session_payload(row[1:])
        except Exception:
            _bad += 1
            continue
    if _bad:
        log.warning(f"session_guard: session bulk rows undecodable: {_bad}/{len(rows or [])}")
    return out


def _audit(c, runtime_id: int, name: str, kind: str, detail: dict) -> None:
    try:
        import json
        c.execute(
            "INSERT INTO grape_t_engine_lifecycle_audit "
            "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
            "VALUES (?,?,?,0,'',?,?)",
            (runtime_id, name or "", kind, json.dumps(detail, ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()))
    except Exception as e:
        log.debug(f"session_guard: audit insert failed (runtime={runtime_id}, kind={kind}): {e}")


def _write_failure(c, runtime_id: int, error_code: str, payload: dict | None = None) -> dict:
    row = _session_row(c, runtime_id)
    if not row:
        return {}
    name = (payload or {}).get("engine") or ""
    streak = int(row[0] or 0) + 1
    total = int(row[1] or 0) + 1
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    threshold = session_timeout_streak_threshold()
    if error_code == ENGINE_MISCONFIGURED:
        cooldown = misconfig_circuit_seconds()
        circuit = True
    elif streak >= threshold:
        cooldown = session_circuit_seconds()
        circuit = True
    else:
        cooldown = session_retry_cooldown_seconds()
        circuit = False
    until = (now + timedelta(seconds=cooldown)).isoformat()
    c.execute(
        "UPDATE agent_runtimes SET session_fail_streak=?, session_fail_total=?, "
        "session_circuit_until=?, session_circuit_half_open=0, "
        "session_last_error_code=?, session_last_failure_at=? WHERE id=?",
        (streak, total, until, error_code, now_iso, int(runtime_id)))
    if error_code == ENGINE_MISCONFIGURED:
        c.execute(
            "UPDATE agent_runtimes SET healthy=0, llm_provider_ok=0, llm_provider_reason=? "
            "WHERE id=?", (str((payload or {}).get("reason") or "")[:255], int(runtime_id)))
        log.error(
            f"ENGINE_MISCONFIGURED: runtime_id={runtime_id} engine={name or '-'} "
            f"reason={str((payload or {}).get('reason') or '')[:240]} "
            f"(healthy=0, llm_provider_ok=0, excluded from scheduling)")
    if circuit:
        log.warning(
            f"ENGINE_SESSION_CIRCUIT_OPEN: runtime_id={runtime_id} engine={name or '-'} "
            f"code={error_code} streak={streak} threshold={threshold} "
            f"cooldown={cooldown}s circuit_open_until={until} (excluded from dispatch)")
    else:
        log.warning(
            f"SESSION_RETRY_COOLDOWN: runtime_id={runtime_id} engine={name or '-'} "
            f"code={error_code} streak={streak}/{threshold} cooldown={cooldown}s "
            f"(requeue must pick another engine)")
    _audit(c, runtime_id, name,
           "session_circuit_open" if circuit else "session_retry_cooldown",
           {"error_code": error_code, "streak": streak, "cooldown_seconds": cooldown,
            "session_circuit_until": until,
            "queue_depth": (payload or {}).get("queue_depth"),
            "disk_avail_bytes": (payload or {}).get("disk_avail_bytes")})
    return {"runtime_id": int(runtime_id), "error_code": error_code, "streak": streak,
            "fail_total": total, "circuit_open": circuit,
            "cooldown_seconds": cooldown, "session_circuit_until": until}


def note_session_failure(runtime_id: int, error_code: str = SESSION_CREATE_BLOCKED,
                         payload: dict | None = None) -> dict:
    rid = int(runtime_id or 0)
    if not rid:
        return {}
    with _lock():
        d = _db()
        c = d.cursor()
        try:
            out = _write_failure(c, rid, error_code, payload)
            d.commit()
        except Exception as e:
            log.warning(f"session_guard: note_session_failure failed (runtime={rid}): {e}")
            try:
                d.rollback()
            except Exception as _rbe:
                log.debug(f"session_guard: rollback failed (runtime={rid}): {_rbe}")
            return {}
    if out and not (payload or {}).get("engine"):
        out["engine"] = _runtime_name(rid)
    return out


def note_session_misconfigured(runtime_id: int, payload: dict | None = None) -> dict:
    return note_session_failure(runtime_id, ENGINE_MISCONFIGURED, payload)


def note_credential_circuit_open(runtime_id: int) -> dict:
    rid = int(runtime_id or 0)
    if not rid:
        return {}
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            if not _session_row(c, rid):
                return {}
            c.execute(
                "UPDATE agent_runtimes SET credential_circuit_open=1, "
                "credential_circuit_opened_at=?, credential_circuit_closed_at='' "
                "WHERE id=?", (now_iso, rid))
            _audit(c, rid, _runtime_name(rid), "credential_circuit_open",
                   {"opened_at": now_iso})
            d.commit()
    except Exception as e:
        log.warning(f"session_guard: note_credential_circuit_open failed (runtime={rid}): {e}")
        return {}
    return {"credential_circuit_open": True,
            "credential_circuit_opened_at": now_iso,
            "credential_circuit_closed_at": ""}


def note_credential_circuit_closed(runtime_id: int) -> dict:
    rid = int(runtime_id or 0)
    if not rid:
        return {}
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            row = _session_row(c, rid)
            if not row:
                return {}
            state = _session_payload(row)
            if not state["credential_circuit_open"]:
                return {}
            cred_opened = state["credential_circuit_opened_at"]
            c.execute(
                "UPDATE agent_runtimes SET credential_circuit_open=0, "
                "credential_circuit_closed_at=? WHERE id=?", (now_iso, rid))
            _audit(c, rid, _runtime_name(rid), "credential_circuit_closed",
                   {"opened_at": cred_opened or "", "closed_at": now_iso})
            d.commit()
    except Exception as e:
        log.warning(f"session_guard: note_credential_circuit_closed failed (runtime={rid}): {e}")
        return {}
    return {"credential_circuit_open": False,
            "credential_circuit_opened_at": cred_opened or "",
            "credential_circuit_closed_at": now_iso}


def note_session_success_cursor(c, runtime_id: int) -> None:
    rid = int(runtime_id or 0)
    if not rid:
        return
    row = _session_row(c, rid)
    if not row:
        return
    streak, _total, until, half, _code, _fat, _sat, _llm, _lpreason, *_cred = row
    if not int(streak or 0) and not until and not int(half or 0):
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    c.execute(
        "UPDATE agent_runtimes SET session_fail_streak=0, session_circuit_until='', "
        "session_circuit_half_open=0, session_last_success_at=? WHERE id=?",
        (now_iso, rid))
    if until:
        log.info(f"ENGINE_SESSION_CIRCUIT_CLOSED: runtime_id={rid} engine="
                 f"{_runtime_name(rid) or '-'} (session succeeded, circuit cleared)")
        _audit(c, rid, "", "session_recovered",
               {"prev_session_circuit_until": until, "trigger": "session_success"})


def note_session_success(runtime_id: int) -> None:
    rid = int(runtime_id or 0)
    if not rid:
        return
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            note_session_success_cursor(c, rid)
            d.commit()
    except Exception as e:
        log.debug(f"session_guard: note_session_success failed (runtime={rid}): {e}")


def note_claim_outcome(c, runtime_id: int, status: str = "") -> dict:
    rid = int(runtime_id or 0)
    if not rid:
        return {}
    row = _session_row(c, rid)
    if not row:
        return {}
    streak, _total, until, half, _code, _fat, _sat, _llm, _lpreason, *_cred = row
    _status = (status or "").strip().lower()
    if _status == "completed":
        note_session_success_cursor(c, rid)
        return {"runtime_id": rid, "status": _status, "released": "",
                "session_fail_streak": 0, "session_circuit_until": ""}
    if int(half or 0) == 0:
        return {}
    _release_half_open(c, rid, f"claim_outcome:{_status or 'unknown'}",
                       {"status": _status, "session_fail_streak": int(streak or 0),
                        "session_circuit_until": until or ""})
    return {"runtime_id": rid, "status": _status, "released": "half_open",
            "session_fail_streak": int(streak or 0), "session_circuit_until": until or ""}


def note_session_probe_started(c, runtime_id: int) -> None:
    rid = int(runtime_id or 0)
    if not rid:
        return
    row = _session_row(c, rid)
    if not row:
        return
    _streak, _total, until, half, code, _fat, _sat, llm_ok, _lp, *_cred = row
    if not until or int(half or 0) != 0 or int(llm_ok if llm_ok is not None else 1) == 0:
        return
    ts = _ts(until)
    if ts is not None and ts > datetime.now(timezone.utc).timestamp():
        return
    c.execute("UPDATE agent_runtimes SET session_circuit_half_open=1 WHERE id=?", (rid,))
    log.info(f"ENGINE_SESSION_HALF_OPEN: runtime_id={rid} engine={_runtime_name(rid) or '-'} "
             f"prev_code={code or '-'} (single probe allowed)")


def mark_provider_state(c, runtime_id: int, ok: bool, reason: str = "",
                        provider: str = "") -> None:
    rid = int(runtime_id or 0)
    if not rid:
        return
    try:
        c.execute(
            "UPDATE agent_runtimes SET llm_provider_ok=?, llm_provider_reason=? WHERE id=?",
            (1 if ok else 0, str(reason or "")[:255], rid))
        if not ok:
            c.execute("UPDATE agent_runtimes SET healthy=0 WHERE id=?", (rid,))
            log.error(f"ENGINE_MISCONFIGURED: runtime_id={rid} engine={_runtime_name(rid) or '-'} "
                      f"provider={provider or '-'} reason={str(reason or '')[:240]} "
                      f"(registration rejected, healthy=0, excluded from scheduling)")
    except Exception as e:
        log.debug(f"session_guard: mark_provider_state failed (runtime={rid}): {e}")


# ===== 换引擎重试（fail_task 收口）=====

def _append_error(task_id: str, entry: dict) -> None:
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(task_id, entry)
    except Exception as e:
        log.debug(f"session_guard: append task error failed (task={task_id}): {e}")


def _merge_event_payload(event_seq, payload: dict) -> None:
    try:
        seq = int(event_seq or 0)
        if not seq:
            return
        from src.domains.runtime.event_store import merge_event_payload
        if not merge_event_payload(seq, {"_session_fail": payload}):
            log.warning(f"session_guard: _session_fail payload not merged (seq={seq}, "
                        f"event missing or write failed); observation kept in task errors only")
    except Exception as e:
        log.debug(f"session_guard: merge event payload failed (seq={event_seq}): {e}")


def has_other_session_engine(task: dict, exclude_runtime_id: int) -> bool:
    pool_tag = (task.get("pool_tag") or task.get("agent_type") or "").strip()
    if not pool_tag:
        return True
    try:
        with _lock():
            rows = _db().cursor().execute(
                "SELECT ar.id, COALESCE(ar.probe_status,''), COALESCE(ar.worker_version,''), "
                "COALESCE(ar.credential_id,0), ar.installed, "
                "ar.healthy, COALESCE(ar.backend_status,''), "
                "COALESCE(ar.circuit_open_until,''), COALESCE(ar.circuit_half_open,0), "
                "COALESCE(ar.session_circuit_until,''), "
                "COALESCE(ar.session_circuit_half_open,0), COALESCE(ar.llm_provider_ok,1), "
                "(SELECT COUNT(*) FROM agent_tasks t WHERE t.runtime_id=ar.id "
                " AND t.status IN ('dispatched','running')), "
                "ar.status, ar.last_seen_at "
                "FROM agent_runtimes ar WHERE ar.id<>? AND EXISTS ("
                "SELECT 1 FROM engine_capabilities ec WHERE ec.runtime_id=ar.id "
                "AND ec.enabled=1 AND (ec.tag=? OR ec.tag='all'))",
                (int(exclude_runtime_id or 0), pool_tag)).fetchall()
    except Exception as e:
        log.debug(f"session_guard: other-engine probe failed (fail-open): {e}")
        return True
    from src.domains.runtime.engine.backend_health import claim_eligible
    from src.domains.runtime.engine.service import _has_verified_executor
    now = datetime.now(timezone.utc).timestamp()
    for (rid, probe_status, worker_version, cred_id, installed, healthy, backend_status,
         circuit_until, circuit_half, session_until, session_half, llm_ok,
         active, status, last_seen_at) in rows or []:
        if not claim_eligible(backend_status or "", circuit_until or "", circuit_half, now):
            continue
        if not session_eligible(session_until or "", session_half, llm_ok, now, active=active):
            continue
        if not _has_verified_executor(
                probe_status or "", worker_version or "",
                credential_id=int(cred_id or 0), installed=installed,
                healthy=healthy, backend_status=backend_status or "",
                cooldown_gate_passed=True, status=status or "",
                last_seen_at=last_seen_at):
            continue
        return True
    return False


def _session_retry_count(c, task_id: str):
    try:
        row = c.execute(
            "SELECT COALESCE(session_retry_count,0) FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
        return (int(row[0] or 0) if row else 0), True
    except Exception as e:
        log.debug(f"session_guard: session_retry_count unavailable (task={task_id}): {e}")
        return 0, False


def _bump_session_retry(c, task_id: str) -> bool:
    try:
        c.execute("UPDATE agent_tasks SET session_retry_count="
                  "COALESCE(session_retry_count,0)+1 WHERE id=?", (task_id,))
        return True
    except Exception as e:
        log.debug(f"session_guard: session_retry_count bump skipped (task={task_id}): {e}")
        return False


def handle_task_failure(task_id: str, task: dict | None, error, exit_code=-1) -> str:
    if not task:
        return "not_session"
    cls = classify_session_failure(error)
    if not cls:
        return "not_session"
    rid = int(task.get("runtime_id") or 0)
    payload = failure_payload(rid, _runtime_name(rid) if rid else "", cls)
    code = payload["error_code"]

    if rid:
        if code == ENGINE_MISCONFIGURED:
            note_session_misconfigured(rid, payload)
        elif code == SESSION_CREATE_BLOCKED:
            note_session_failure(rid, code, payload)
    _append_error(task_id, {
        "error_code": code,
        "engine_id": payload["engine_id"],
        "queue_depth": payload["queue_depth"],
        "disk_avail_bytes": payload["disk_avail_bytes"],
        "engine": payload["engine"],
        "stage": payload["stage"],
        "reason": payload["reason"][:240],
        "note": "session channel failure classified" if code != SESSION_CREATE_BLOCKED
                else "session/new blocked (engine reachable, no response in budget)",
    })
    _merge_event_payload((task or {}).get("event_seq"), payload)

    if code == ENGINE_UNREACHABLE or not rid:
        return "observed"

    try:
        with _lock():
            c = _db().cursor()
            row = c.execute(
                "SELECT status, attempts FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            retry_count, retry_column = _session_retry_count(c, task_id)
    except Exception as e:
        log.warning(f"session_guard: load task {task_id} failed: {e}")
        return "observed"
    if not row:
        return "observed"
    status, attempts = row[0], int(row[1] or 0)
    if status == "queued":
        return "already_requeued"
    if status != "running":
        return "observed"

    max_retry = session_max_retry()
    # 专用计数优先（与 #403 的 attempts 解耦）；缺列才退回历史 attempts 口径。
    used = retry_count if retry_column else attempts
    counter = "session_retry_count" if retry_column else "attempts(legacy)"
    if used >= max_retry:
        _append_error(task_id, {
            "error_code": f"{code}_EXHAUSTED",
            "attempts": used, "max": max_retry, "counter": counter,
            "engine_id": payload["engine_id"], "engine": payload["engine"],
            "queue_depth": payload["queue_depth"],
            "disk_avail_bytes": payload["disk_avail_bytes"],
            "reason": payload["reason"][:240],
            "note": "session retry attempts exhausted; task will be failed",
        })
        log.warning(f"SESSION_RETRY_EXHAUSTED: task_id={task_id} code={code} "
                    f"engine_id={rid} {counter}={used}/{max_retry}")
        return "exhausted"

    if not has_other_session_engine(task, rid):
        _append_error(task_id, {
            "error_code": "NO_SESSION_ENGINE_AVAILABLE",
            "engine_id": payload["engine_id"], "engine": payload["engine"],
            "queue_depth": payload["queue_depth"],
            "disk_avail_bytes": payload["disk_avail_bytes"],
            "reason": payload["reason"][:240],
            "note": "no other healthy engine in pool; failing instead of hanging",
        })
        log.warning(f"SESSION_RETRY_NO_ENGINE: task_id={task_id} code={code} "
                    f"excluded_runtime={rid} pool_tag={task.get('pool_tag') or ''}")
        return "exhausted"

    from src.domains.runtime.engine.transient_retry import _do_requeue
    _do_requeue(task_id)
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row[0] != "queued":
            log.warning(f"session_guard: requeue task {task_id} did not reach queued "
                        f"(status={row[0] if row else 'vanished'})")
            return "observed"
    except Exception as _vq:
        log.debug(f"session_guard: requeue status verify failed (task={task_id}): {_vq}")
    if retry_column:
        try:
            with _lock():
                d = _db()
                c2 = d.cursor()
                if _bump_session_retry(c2, task_id):
                    d.commit()
        except Exception as _be:
            log.debug(f"session_guard: session retry counter bump failed (task={task_id}): {_be}")
    _append_error(task_id, {
        "error_code": "SESSION_RETRY",
        "failed_error_code": code,
        "attempt": used + 1, "max": max_retry, "counter": counter,
        "engine_id": payload["engine_id"], "engine": payload["engine"],
        "queue_depth": payload["queue_depth"],
        "disk_avail_bytes": payload["disk_avail_bytes"],
        "reason": payload["reason"][:240],
        "note": "requeued to another healthy engine (same engine session-cooled)",
    })
    log.info(f"SESSION_RETRY_REQUEUE: task_id={task_id} code={code} "
             f"excluded_runtime={rid} {counter}={used + 1}/{max_retry}")
    return "requeued"