from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import NoReturn

from fastapi import HTTPException

from src.kernel.config import log


DENY_REASONS = ("cross_account", "cross_runtime", "task_not_found", "credential_not_found",
                "unbound")

DENIED_METRIC = "grape_runtime_task_access_denied_total"
LEGACY_METRIC = "grape_runtime_task_access_legacy_runtime_total"

#: 拒绝日志聚合口径（Issue #5291）。洪水形态是陈旧任务指针的紧循环重试：同一
#: (task_id, credential_id, reason) 在数分钟内被拒上万次（实测 21–75 条/秒持续 6
#: 分钟），ops 错误日志只展示日志尾部，逐条 1:1 落盘会让单任务把其它告警挤出可见
#: 窗口。故窗内只落首条原文，其余折叠成计数，收尾行带累计次数，取证字段不丢失。
DENY_LOG_WINDOW_SEC = 60.0
#: 聚合状态上限。键里的 task_id 来自请求（调用方可控），不封顶会随任务量放大内存。
DENY_LOG_MAX_KEYS = 1024
#: 单键计数达此值即提前收口一条聚合行，长洪水不必等窗口结束才显形。
DENY_LOG_FLUSH_COUNT = 1000

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
#: (task_id, credential_id, reason) → 当前窗口状态：start（monotonic 窗口起点）、
#: count（窗内拒绝次数，含已输出的首条）、first/last（窗内首末拒绝时间）、
#: touch（最近触达时刻，供 LRU 淘汰）。
_DENY_LOG: dict[tuple[str, int, str], dict] = {}


def _api_access_deps():
    from src.api import auth_caps as _api_auth_caps, deps as _api_deps
    return _api_auth_caps, _api_deps


def _install(registry) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "denied": Counter(
                    DENIED_METRIC,
                    "Runtime worker task-scoped requests denied by task access check, by enum reason.",
                    ["reason"],
                    registry=registry,
                ),
                "legacy": Counter(
                    LEGACY_METRIC,
                    "Task accesses allowed via owner fallback on legacy runtime rows "
                    "(agent_runtimes row exists with credential_id empty/0), drives credential backfill audit. "
                    "Tasks with no runtime row at all (unclaimed pool tasks, stale reclaims, dangling refs) are NOT counted.",
                    registry=registry,
                ),
            }
        except Exception:
            return False
        _INSTALLS.append(_inst)
        return True


def _ensure_install() -> None:
    if not _INSTALLS:
        try:
            from src.domains.insight.observability import registry as _obs_registry
            _install(_obs_registry)
        except Exception:
            pass


def _inc_denied(reason: str) -> None:
    if reason not in DENY_REASONS:
        raise ValueError(f"unknown task access deny reason: {reason!r}")
    with _LOCK:
        for inst in _INSTALLS:
            inst["denied"].labels(reason=reason).inc()


def _inc_legacy() -> None:
    with _LOCK:
        for inst in _INSTALLS:
            inst["legacy"].inc()


def _mono() -> float:
    """窗口计时时钟：单调时钟，墙钟跳变（校时/漂移）不会缩短或拉长窗口。"""
    return time.monotonic()


def _deny_log_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _deny_log_summary(key: tuple[str, int, str], ent: dict) -> str:
    """已收口窗口的聚合行：计数 + 窗口长度 + 首末时间，保留 task/credential/reason 取证。"""
    return (f"runtime task access denied (aggregated): task={key[0]} "
            f"credential_id={key[1]} reason={key[2]} count={int(ent['count'])} "
            f"window={int(DENY_LOG_WINDOW_SEC)}s first={ent['first']} last={ent['last']}")


def _log_denied(task_id: str, credential_id: int, reason: str) -> None:
    """同一 (task_id, credential_id, reason) 在窗口内只落首条原文，其余折叠成计数。

    收尾行只在窗口翻转、计数达 ``DENY_LOG_FLUSH_COUNT``、状态被淘汰三个时点补发；
    三个时点都要求 ``count > 1``——每窗只被拒一次的稀疏键保持「一次拒绝一行原文」，
    聚合不给它们翻倍。状态更新在模块既有 ``_LOCK`` 内完成，日志在锁外发出：日志
    handler 的 I/O 不进拒绝路径的临界区。
    """
    key = (str(task_id or ""), int(credential_id or 0), str(reason or ""))
    now = _mono()
    iso = _deny_log_iso()
    lines: list[str] = []
    with _LOCK:
        ent = _DENY_LOG.get(key)
        if ent is not None and (now - float(ent["start"])) >= DENY_LOG_WINDOW_SEC:
            if int(ent["count"]) > 1:
                lines.append(_deny_log_summary(key, ent))
            ent = None
            _DENY_LOG.pop(key, None)
        if ent is None:
            _DENY_LOG[key] = {"start": now, "count": 1, "first": iso, "last": iso,
                              "touch": now}
            lines.append(f"runtime task access denied: task={key[0]} "
                         f"credential_id={key[1]} reason={key[2]}")
        else:
            ent["count"] = int(ent["count"]) + 1
            ent["last"] = iso
            ent["touch"] = now
            if int(ent["count"]) >= DENY_LOG_FLUSH_COUNT:
                lines.append(_deny_log_summary(key, ent))
                _DENY_LOG.pop(key, None)
        overflow = len(_DENY_LOG) - DENY_LOG_MAX_KEYS
        if overflow > 0:
            _stale = sorted(_DENY_LOG, key=lambda k: float(_DENY_LOG[k]["touch"]))[:overflow]
            for stale_key in _stale:
                stale_ent = _DENY_LOG.pop(stale_key)
                if int(stale_ent["count"]) > 1:
                    lines.append(_deny_log_summary(stale_key, stale_ent))
    for line in lines:
        log.warning(line)


def _deny(task_id: str, credential_id: int, reason: str) -> NoReturn:
    _ensure_install()
    _inc_denied(reason)
    _log_denied(task_id, credential_id, reason)
    raise HTTPException(status_code=404, detail="not found")


def _owner_matches(task_user_id: str, task_account: str,
                   cred_owner_id: str, cred_owner_name: str) -> bool:
    tu = str(task_user_id or "").strip()
    co = str(cred_owner_id or "").strip()
    if tu and co:
        if tu == co:
            return True
        if tu.isdigit() and co.isdigit() and int(tu) == int(co):
            return True
    ta = str(task_account or "").strip()
    cn = str(cred_owner_name or "").strip()
    if ta and cn and ta == cn:
        return True
    return False


def _event_engine_anchor(cursor, event_seq: int):
    if not event_seq:
        return None
    try:
        row = cursor.execute(
            "SELECT runtime FROM events WHERE seq=?", (int(event_seq),)).fetchone()
    except Exception:
        return None
    name = (row[0] or "").strip() if row else ""
    if not name:
        return None
    try:
        from src.domains.runtime.engine.instances import resolve_instance_id
        runtime_id = int(resolve_instance_id(name) or 0)
    except Exception:
        return None
    if not runtime_id:
        return None
    try:
        row = cursor.execute(
            "SELECT credential_id, host_name FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    return row[0], row[1] or ""


def _load_task_read_anchors(task_id: str):
    from src.kernel import db_registry as _dbreg
    from src.kernel.task_states import TERMINAL_TASK_STATUSES
    if _dbreg.db_lock_held():
        _ctx = _dbreg.cursor_for("runtime")
    else:
        _ctx = _dbreg.read_cursor_for("runtime")
    with _ctx as c:
        c.execute(
            "SELECT t.user_id, t.account, t.repo_key, r.credential_id, r.host_name, "
            "r.id, t.event_seq, t.status, t.runtime_id "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            "WHERE t.id=?",
            (task_id,),
        )
        row = c.fetchone()
        if not row:
            return None
        task = {
            "user_id": row[0] or "",
            "account": row[1] or "",
            "repo_key": row[2] or "",
            "has_runtime": row[5] is not None,
            "runtime_credential_id": row[3],
            "host_name": row[4] or "",
        }
        if (not task["has_runtime"] and int(row[8] or 0) == 0
                and int(row[6] or 0) > 0
                and (row[7] or "") in TERMINAL_TASK_STATUSES):
            anchor = _event_engine_anchor(c, row[6])
            if anchor:
                task["has_runtime"] = True
                task["runtime_credential_id"] = anchor[0]
                task["host_name"] = anchor[1]
        return task


def is_platform_admin(user: dict) -> bool:
    return (str(user.get("token_type") or "") == "admin"
            or bool(user.get("is_platform_admin")))


def _member_repo_keys(user_id: str) -> set[str]:
    if not user_id:
        return set()
    try:
        from src.domains.mgmt import public as _mgmt_pub
        from src.kernel.repo_key import repo_key_candidates, repo_key_casefold
        keys: set[str] = set()
        for repo in (_mgmt_pub.get_managed_repos(user_id) or []):
            for cand in repo_key_candidates(repo.get("repo_key") or ""):
                keys.add(repo_key_casefold(cand))
        return keys
    except Exception:
        return set()


def _load_owned_credentials(vis: dict) -> None:
    from src.kernel import db_registry as _dbreg
    if _dbreg.db_lock_held():
        _ctx = _dbreg.cursor_for("runtime")
    else:
        _ctx = _dbreg.read_cursor_for("runtime")
    with _ctx as c:
        c.execute("SELECT id, owner_id, owner_name, device_name FROM runtime_credentials")
        rows = c.fetchall()
    for cred_id, owner_id, owner_name, device_name in rows:
        if not _owner_matches(vis["user_id"], vis["username"],
                              owner_id or "", owner_name or ""):
            continue
        try:
            vis["credential_ids"].add(int(cred_id))
        except (TypeError, ValueError):
            continue
        device = str(device_name or "").strip()
        if device:
            vis["device_names"].add(device)


def load_user_visibility(user: dict) -> dict:
    user = user or {}
    vis = {
        "admin": is_platform_admin(user),
        "user_id": str(user.get("id") or "").strip(),
        "username": str(user.get("username") or "").strip(),
        "credential_ids": set(),
        "device_names": set(),
        "repo_keys": set(),
    }
    if vis["admin"] or not (vis["user_id"] or vis["username"]):
        return vis
    _load_owned_credentials(vis)
    vis["repo_keys"] = _member_repo_keys(vis["user_id"])
    return vis


def engine_visible(credential_id, host_name, vis: dict) -> bool:
    if vis.get("admin"):
        return True
    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid:
        return cid in vis["credential_ids"]
    if not vis["device_names"]:
        return False
    from src.domains.runtime.engine.instances import local_engine_device_name
    return local_engine_device_name(host_name or "") in vis["device_names"]


def task_visible(task: dict, vis: dict) -> bool:
    if vis.get("admin"):
        return True
    if _owner_matches(str(task.get("user_id") or ""), str(task.get("account") or ""),
                      vis["user_id"], vis["username"]):
        return True
    repo_key = str(task.get("repo_key") or "")
    if repo_key and vis["repo_keys"]:
        from src.kernel.repo_key import repo_key_candidates, repo_key_casefold
        if any(repo_key_casefold(c) in vis["repo_keys"]
               for c in repo_key_candidates(repo_key)):
            return True
    if not task.get("has_runtime"):
        return False
    return engine_visible(task.get("runtime_credential_id"), task.get("host_name"), vis)


def session_task_runtime_binding(user: dict) -> tuple[bool, int, str]:
    _api_auth_caps, _api_deps = _api_access_deps()
    if not _api_auth_caps.is_worker_session(user):
        return (False, 0, "not_worker")
    task_id = str((user or {}).get("session_key") or "").strip()
    if not task_id:
        return (True, 0, "no_session_key")
    try:
        from src.domains.runtime.public import read_one_any as _read
        row = _read("task_brief_row", (task_id,))
    except Exception:
        log.warning(f"runtime session task lookup failed: task={task_id}")
        return (True, 0, "lookup_error")
    if not row:
        return (True, 0, "task_not_found")
    try:
        rid = int(row[3] or 0)
    except (TypeError, ValueError):
        return (True, 0, "runtime_unclaimed")
    if not rid:
        return (True, 0, "runtime_unclaimed")
    return (True, rid, "ok")


def ensure_session_runtime_read(user: dict, runtime_id: int) -> bool:
    is_worker, rid, state = session_task_runtime_binding(user)
    if not is_worker:
        return False
    if not rid:
        _ensure_install()
        _inc_denied("unbound")
        log.warning(f"runtime session read denied: runtime={runtime_id} reason={state}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "RUNTIME_READ_UNBOUND",
            "message": "worker session is not bound to a runtime; runtime task/health "
                       "reads require the session task to be claimed by a device",
        })
    if int(runtime_id) != rid:
        _ensure_install()
        _inc_denied("cross_runtime")
        log.warning(f"runtime session read denied: runtime={runtime_id} "
                    f"session_runtime={rid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "RUNTIME_READ_FORBIDDEN",
            "message": "worker session may only read the runtime its own task runs on",
        })
    return True


def _deny_user_access(task_id: str, reason: str) -> NoReturn:
    _ensure_install()
    _inc_denied(reason)
    log.warning(f"runtime task user access denied: task={task_id} reason={reason}")
    raise HTTPException(status_code=404, detail="not found")


def ensure_task_user_access(task_id: str, user: dict) -> None:
    task = _load_task_read_anchors(task_id)
    if not task:
        _deny_user_access(task_id, "task_not_found")
    if str((user or {}).get("auth_type") or "") == "api_key":
        _, _api_deps = _api_access_deps()
        _rk = str(task.get("repo_key") or "")
        if not _rk:
            _deny_user_access(task_id, "cross_account")
        _api_deps.check_repo_access(user, _rk)
    if task_visible(task, load_user_visibility(user)):
        return
    _deny_user_access(task_id, "cross_account")


def ensure_task_access(task_id: str, credential_id: int) -> None:
    from src.kernel import db_registry as _dbreg
    if _dbreg.db_lock_held():
        _ctx = _dbreg.cursor_for("runtime")
    else:
        _ctx = _dbreg.read_cursor_for("runtime")
    with _ctx as c:
        c.execute(
            "SELECT t.user_id, t.account, t.runtime_id, r.credential_id, r.id IS NULL "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            "WHERE t.id=?",
            (task_id,),
        )
        trow = c.fetchone()
        _no_runtime_row = bool(trow[4]) if trow else False
        crow = None
        if trow:
            c.execute("SELECT scope, owner_name, owner_id FROM runtime_credentials WHERE id=?",
                      (credential_id,))
            crow = c.fetchone()
    if not trow:
        _deny(task_id, credential_id, "task_not_found")
    if crow is None:
        _deny(task_id, credential_id, "credential_not_found")
    scope = (crow[0] or "").strip().lower() or "global"
    owner_match = _owner_matches(trow[0] or "", trow[1] or "", crow[2] or "", crow[1] or "")
    same_owner = (scope == "user" and owner_match)
    runtime_cred_id = 0
    if trow[3] is not None:
        try:
            runtime_cred_id = int(trow[3])
        except (ValueError, TypeError):
            runtime_cred_id = 0
    if runtime_cred_id and runtime_cred_id == int(credential_id):
        return
    if not runtime_cred_id:
        if owner_match:
            _ensure_install()
            if not _no_runtime_row:
                _inc_legacy()
            return
        _deny(task_id, credential_id, "cross_account")
    if same_owner:
        return
    _deny(task_id, credential_id, "cross_account" if scope == "user" else "cross_runtime")
