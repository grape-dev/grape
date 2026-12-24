"""可认领判定的单一真源（引擎可用性 → 容量 → 任务路由 → selector/pool → 磁盘）。

三个入口此前各写一套判定：claim_by_tag（池认领）走
``backend_health.claim_allowed`` + ``_has_verified_executor`` + 容量闸；定向 claim
只走 ``claim_allowed``（不看执行器可信度）；重派选引擎则是一条
``status='online' AND healthy=1`` 的 SQL，完全不过 half-open/容量。结果同一引擎
在一个入口可认领、在另一个入口被拒（devbox 链上 runtime_id=NULL 与 claim 拒认领
两套行为即由此而来）。

本模块把判定收敛为固定顺序，命中即返回稳定 reason：

1. 引擎后端可用性：``backend_status`` 熔断 + 冷却 + half-open。冷却已过即放行
   一次半开试探，此时不再用该行 stale 的 ``healthy=0`` 二次拒绝——否则
   ``backend_status=unavailable`` 的引擎永远无法用一次真实执行自证恢复；
2. session 通道闸（session/new 熔断与 backend 熔断同尺）；
3. 执行器可信度：``probe_status`` / ``worker_version`` / ``installed``；
4. 容量：provider 容量满；worker（凭据）并发满；
5. 任务路由：``runtime_id`` 绑定；``COALESCE(runtime_id,0)=0`` 视为回池，按池认领；
6. ``pool_selector`` 圈池与 ``pool_engine_ids`` 名单；
7. 磁盘：worktree 空间不足/清理失败，reason 明确为 ``disk``。

新增闸门只改这里，三个调用点只翻译 reason。判定本身不写库；需要指标的调用点
沿用既有 ``_note_disk_decision`` / claim_metrics 口径。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from src.kernel.config import log


@dataclass(frozen=True)
class ClaimBlock:
    allowed: bool
    reason: str = ""
    detail: str = ""


def _allow() -> ClaimBlock:
    return ClaimBlock(True, "")


def _block(reason: str, detail: str = "") -> ClaimBlock:
    return ClaimBlock(False, reason, detail)


_SESSION_CAPACITY_COLUMNS = ("session_circuit_until", "session_circuit_half_open",
                              "llm_provider_ok")
_CAPACITY_SELECT_COLUMNS = _SESSION_CAPACITY_COLUMNS + ("runtime_type", "runtime_info")


def _is_missing_column_error(exc: Exception, columns) -> bool:
    """只匹配「缺列」SQL 错误；其它 SQL/连接错误不得借老库降级掩盖。

    按方言精确匹配报错里的列名：SQLite ``no such column: x``、
    MySQL ``Unknown column 'x'``、PostgreSQL ``column "x" does not exist``。
    """
    text = str(exc or "").lower()
    for col in columns:
        name = re.escape(str(col).lower())
        if re.search(
                rf"no such column:?\s*['\"]?{name}(?:['\"]|\b)"
                rf"|unknown column\s+['\"]?{name}(?:['\"]|\b)"
                rf"|(?:column\s+)?['\"]?{name}['\"]?\s+(?:does not exist|doesn't exist)",
                text):
            return True
    return False


def _capacity_compat_defaults(rid) -> tuple:
    """老库缺 session/容量列时的安全默认行：无熔断、llm 可用、容量字段空缺省。"""
    return (rid, "", "{}", "", 0, 1)


def _read_capacity_compat_rows(cursor, runtime_ids: list[int]):
    """缺列时批量取仍存在的 runtime_type/runtime_info；二者也不存在则用默认值。

    仅「缺列」错误可降级；锁/连接等其它读取失败返回 read_error，调用方按
    fail-closed 拒绝认领，不能伪装成老库安全默认值。返回 (rows, read_error)，
    rows 形态与 _SESSION_CAPACITY_SELECT 一致；缺行（runtime 不存在）不出现在 rows。
    """
    ids = [int(x) for x in runtime_ids]
    if not ids:
        return [], False
    marks = ",".join("?" * len(ids))
    try:
        _rows = cursor.execute(
            "SELECT id, COALESCE(runtime_type,''), COALESCE(runtime_info,'{}') "
            f"FROM agent_runtimes WHERE id IN ({marks})", tuple(ids)).fetchall() or []
    except Exception as _exc:
        if _is_missing_column_error(_exc, ("runtime_type", "runtime_info")):
            return [_capacity_compat_defaults(rid) for rid in ids], False
        log.warning(f"claim gate: capacity compat bulk row read failed for "
                    f"{len(ids)} runtimes: {_exc}")
        return [], True
    by_id = {}
    for _row in _rows:
        try:
            _rid = int(_row[0])
        except (TypeError, ValueError):
            continue
        by_id[_rid] = (_row[0], _row[1] or "", _row[2] or "{}", "", 0, 1)
    return [by_id[rid] for rid in ids if rid in by_id], False


def _read_capacity_compat_row(cursor, runtime_id: int):
    """单条路径（老调用方/测试）复用批量实现，保证降级口径一致。"""
    rows, read_error = _read_capacity_compat_rows(cursor, [runtime_id])
    if read_error:
        return None, True
    if rows:
        return rows[0], False
    return None, False


def _empty_probe_state(read_error: bool = False) -> dict:
    return {"probe_status": "", "credential_id": 0, "installed": False,
            "healthy": None, "backend_status": "", "worker_version": "",
            "circuit_open_until": "", "circuit_half_open": 0,
            "runtime_type": "", "runtime_info": "{}",
            "capacity_loaded": False, "session_loaded": False,
            "session_until": "", "session_half": 0, "llm_ok": 1,
            "row_found": False, "read_error": read_error}


_SESSION_CAPACITY_SELECT = (
    "SELECT id, COALESCE(runtime_type,''), COALESCE(runtime_info,'{}'), "
    "COALESCE(session_circuit_until,''), COALESCE(session_circuit_half_open,0), "
    "COALESCE(llm_provider_ok,1)")


def _apply_session_capacity_row(state: dict, row) -> None:
    if not row or len(row) < 6:
        return
    state["runtime_type"] = row[1] or ""
    state["runtime_info"] = row[2] or "{}"
    state["session_until"] = row[3] or ""
    try:
        state["session_half"] = int(row[4] or 0)
    except (TypeError, ValueError):
        state["session_half"] = 0
    try:
        state["llm_ok"] = int(row[5] if row[5] is not None else 1)
    except (TypeError, ValueError):
        state["llm_ok"] = 1
    state["session_loaded"] = True
    state["capacity_loaded"] = True


def _runtime_probe_state(cursor, runtime_id: int) -> dict:
    """一次取回引擎判定所需字段（缺列的老库按缺省值降级，不抛异常）。"""
    out = _empty_probe_state()
    try:
        row = cursor.execute(
            "SELECT probe_status, credential_id, installed, healthy, "
            "COALESCE(backend_status,''), worker_version "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception:
        try:
            row = cursor.execute(
                "SELECT probe_status, credential_id, installed, healthy "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        except Exception:
            out["read_error"] = True
            row = None
    if not row:
        return out
    out["row_found"] = True
    out.update(probe_status=(row[0] or ""), credential_id=(row[1] or 0),
               installed=bool(row[2]), healthy=bool(row[3]))
    if len(row) > 4:
        out["backend_status"] = row[4] or ""
    if len(row) > 5:
        out["worker_version"] = row[5] or ""
    try:
        crow = cursor.execute(
            "SELECT COALESCE(circuit_open_until,''), COALESCE(circuit_half_open,0) "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception as _cexc:
        if _is_missing_column_error(_cexc, ("circuit_open_until",
                                             "circuit_half_open")):
            crow = None
        else:
            log.warning(f"claim gate: circuit state read failed for {runtime_id}: {_cexc}")
            out["read_error"] = True
            crow = None
    if crow:
        out["circuit_open_until"] = crow[0] or ""
        try:
            out["circuit_half_open"] = int(crow[1] or 0)
        except (TypeError, ValueError):
            out["circuit_half_open"] = 0
    try:
        erow = cursor.execute(
            _SESSION_CAPACITY_SELECT + " FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
    except Exception as _sexc:
        # 老库缺 session/容量列：安全默认值降级（不因缺列全量拒领）；
        # 其它 SQL/连接错误必须 fail-closed，不能当「无 session 状态」放行。
        if _is_missing_column_error(_sexc, _CAPACITY_SELECT_COLUMNS):
            erow, _compat_read_error = _read_capacity_compat_row(cursor, runtime_id)
            if _compat_read_error:
                out["read_error"] = True
        else:
            log.warning(f"claim gate: session/capacity state read failed for "
                        f"{runtime_id}: {_sexc}")
            out["read_error"] = True
            erow = None
    if erow:
        _apply_session_capacity_row(out, erow)
    return out


def runtime_probe_states(cursor, runtime_ids) -> dict:
    """批量取多个引擎的判定状态（两条查询覆盖全部候选，不逐候选往返）。"""
    ids = [int(x) for x in (runtime_ids or []) if int(x or 0) > 0]
    if not ids:
        return {}
    out = {rid: _empty_probe_state() for rid in ids}
    marks = ",".join("?" * len(ids))
    try:
        rows = cursor.execute(
            "SELECT id, probe_status, credential_id, installed, healthy, "
            "COALESCE(backend_status,''), worker_version "
            f"FROM agent_runtimes WHERE id IN ({marks})", tuple(ids)).fetchall()
    except Exception:
        try:
            rows = cursor.execute(
                "SELECT id, probe_status, credential_id, installed, healthy "
                f"FROM agent_runtimes WHERE id IN ({marks})", tuple(ids)).fetchall()
        except Exception:
            for st in out.values():
                st["read_error"] = True
            return out
    for row in rows or []:
        try:
            rid = int(row[0])
        except (TypeError, ValueError):
            log.debug("claim gate: skip non-numeric runtime row id %r", row[0])
            continue
        st = out.get(rid)
        if st is None:
            continue
        st["row_found"] = True
        st.update(probe_status=(row[1] or ""), credential_id=(row[2] or 0),
                  installed=bool(row[3]), healthy=bool(row[4]))
        if len(row) > 5:
            st["backend_status"] = row[5] or ""
        if len(row) > 6:
            st["worker_version"] = row[6] or ""
    try:
        crows = cursor.execute(
            "SELECT id, COALESCE(circuit_open_until,''), COALESCE(circuit_half_open,0) "
            f"FROM agent_runtimes WHERE id IN ({marks})", tuple(ids)).fetchall()
    except Exception as _cexc:
        if _is_missing_column_error(_cexc, ("circuit_open_until",
                                             "circuit_half_open")):
            crows = []
        else:
            log.warning(f"claim gate: circuit state bulk read failed for "
                        f"{len(ids)} runtimes: {_cexc}")
            for st in out.values():
                st["read_error"] = True
            crows = []
    for crow in crows or []:
        st = out.get(int(crow[0] or 0))
        if st is None:
            continue
        st["circuit_open_until"] = crow[1] or ""
        try:
            st["circuit_half_open"] = int(crow[2] or 0)
        except (TypeError, ValueError):
            st["circuit_half_open"] = 0
    try:
        erows = cursor.execute(
            _SESSION_CAPACITY_SELECT +
            f" FROM agent_runtimes WHERE id IN ({marks})", tuple(ids)).fetchall()
    except Exception as _sexc:
        if _is_missing_column_error(_sexc, _CAPACITY_SELECT_COLUMNS):
            # 老库缺 session/容量列：一次批量取仍存在的 runtime_type/runtime_info
            # 回安全默认行（缺列时避免逐 runtime N 次查询）。
            erows, _compat_read_error = _read_capacity_compat_rows(cursor, ids)
            if _compat_read_error:
                for st in out.values():
                    st["read_error"] = True
        else:
            log.warning(f"claim gate: session/capacity bulk read failed for "
                        f"{len(ids)} runtimes: {_sexc}")
            for st in out.values():
                st["read_error"] = True
            erows = []
    for erow in erows or []:
        try:
            st = out.get(int(erow[0] or 0))
        except (TypeError, ValueError):
            log.debug("claim gate: skip non-numeric runtime extra id %r", erow[0] if erow else None)
            continue
        if st is not None:
            _apply_session_capacity_row(st, erow)
    return out


def half_open_probe_pending(state: dict, now: float | None = None) -> bool:
    """后端处于熔断态但冷却已过且半开占位为空 → 本次可放行一次半开试探。"""
    from src.domains.runtime.engine.backend_health import (
        BLOCKING_STATUSES, claim_eligible, _ts,
    )
    from datetime import datetime, timezone

    _status = str(state.get("backend_status") or "").strip().lower()
    if _status not in BLOCKING_STATUSES:
        return False
    _now = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    _until = str(state.get("circuit_open_until") or "")
    _half = int(state.get("circuit_half_open") or 0)
    if _half:
        return False
    if not _until:
        return False
    _ts_val = _ts(_until)
    return bool(_ts_val is not None and _ts_val <= _now)


def engine_claim_block(cursor, runtime_id: int, *, now: float | None = None,
                       include_worker: bool = True,
                       check_executor: bool = True,
                       check_capacity: bool = True,
                       state: dict | None = None,
                       capacity_cache: dict | None = None) -> ClaimBlock:
    """引擎级判定：后端可用性（含 half-open）→ session 闸 → 执行器 → 容量。

    Lock contract：调用方已持有 db_lock（或只读游标）。候选择引擎时调用方可
    传入已批量取回的 ``state`` 与单次判定内共享的 ``capacity_cache``。
    """
    state = state if state is not None else _runtime_probe_state(cursor, runtime_id)
    if state.get("read_error"):
        log.warning(f"claim gate: runtime state read failed for {runtime_id}; fail-closed")
        return _block("runtime_read_error",
                      detail="read agent_runtimes failed; claim denied (fail-closed)")
    if not state.get("row_found"):
        # 行不存在：候选 runtime 已被删或 id 非法，fail-closed 拒绝（旧定向 claim 读取
        # 失败即拒绝；缺观测不是可认领凭据）。
        return _block("runtime_missing",
                      detail=f"runtime {runtime_id} not found; claim denied (fail-closed)")
    _probe = half_open_probe_pending(state, now)
    if not check_executor:
        # 定向认领由 worker 自己按 runtime_id 取活，身份/存活已由这次调用证明；
        # 本入口只收敛后端可用性（half-open）与容量闸，不重复用探活行判死。
        _probe = False
    if not _probe:
        from src.domains.runtime.engine.backend_health import claim_eligible
        if not claim_eligible(state.get("backend_status") or "",
                              state.get("circuit_open_until") or "",
                              state.get("circuit_half_open") or 0, now):
            return _block(f"backend_{str(state.get('backend_status') or 'unknown').lower()}",
                          detail=f"circuit_open_until={state.get('circuit_open_until') or '-'}")
    try:
        from src.domains.runtime.engine import session_guard
        if state.get("session_loaded"):
            _st_allowed = session_guard.session_eligible(
                state.get("session_until") or "",
                state.get("session_half") or 0,
                state.get("llm_ok"), now)
            if not _st_allowed:
                _half = int(state.get("session_half") or 0)
                if _half and session_guard.session_eligible(
                        state.get("session_until") or "", 0,
                        state.get("llm_ok"), now):
                    # Rare half-open release needs the active-task check/write.
                    _st_allowed = session_guard.session_claim_allowed(
                        runtime_id, now=now, cursor=cursor)
            if not _st_allowed:
                return _block("session_circuit", detail="session channel circuit open")
        elif not session_guard.session_claim_allowed(runtime_id, now=now, cursor=cursor):
            return _block("session_circuit", detail="session channel circuit open")
    except Exception as _se:  # noqa: BLE001 - session 闸故障必须 fail-closed
        log.warning(f"claim gate: session gate failed for {runtime_id}: {_se}")
        return _block("session_read_error",
                      detail="session gate check failed; claim denied (fail-closed)")
    from src.domains.runtime.engine.service import (
        _claim_reject_reason, _has_verified_executor,
    )
    if not check_executor:
        state = dict(state)
        state["probe_status"] = ""
        state["backend_status"] = ""
        state["healthy"] = True
        state["worker_version"] = ""
        state["installed"] = True
    _healthy = None if _probe else bool(state.get("healthy"))
    _backend = "" if _probe else (state.get("backend_status") or "")
    if not _has_verified_executor(
            state.get("probe_status") or "",
            state.get("worker_version") or "",
            credential_id=int(state.get("credential_id") or 0),
            installed=bool(state.get("installed")),
            healthy=_healthy,
            backend_status=_backend,
            cooldown_gate_passed=_probe):
        _reason = _claim_reject_reason(
            state.get("probe_status") or "",
            int(state.get("credential_id") or 0),
            state.get("installed"), state.get("healthy"),
            state.get("backend_status") or "",
            cooldown_gate_passed=_probe)
        return _block(_reason)
    if check_capacity:
        try:
            from src.domains.runtime.engine.service import _engine_claim_capacity_state
            _runtime_row = (
                (state.get("runtime_type") or "", state.get("runtime_info") or "{}")
                if state.get("capacity_loaded") else None)
            _cap_blocked, _cap_detail, _pid = _engine_claim_capacity_state(
                cursor, runtime_id, capacity_cache=capacity_cache,
                runtime_row=_runtime_row)
            if _cap_blocked:
                return _block("sandbox_capacity", detail=_cap_detail or "")
        except Exception as _ce:  # noqa: BLE001 - 容量判定故障必须 fail-closed
            log.warning(f"claim gate: capacity check failed for {runtime_id}: {_ce}")
            return _block("capacity_read_error",
                          detail="capacity check failed; claim denied (fail-closed)")
    if include_worker and int(state.get("credential_id") or 0):
        try:
            from src.domains.runtime.engine.service import _worker_saturated
            if _worker_saturated(cursor, int(state.get("credential_id") or 0)):
                return _block("worker_saturated")
        except Exception as _we:  # noqa: BLE001 - 并发闸故障必须 fail-closed
            log.warning(f"claim gate: worker saturation check failed for "
                        f"{runtime_id}: {_we}")
            return _block("worker_saturated_read_error",
                          detail="worker saturation check failed; claim denied (fail-closed)")
    return _allow()


def _json_ids(raw) -> list:
    try:
        ids = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(ids, list):
        return []
    out = []
    for item in ids:
        try:
            val = int(item)
        except (TypeError, ValueError):
            log.debug(f"claim gate: skip non-numeric pool engine id {item!r}")
            continue
        if val > 0:
            out.append(val)
    return out


def _json_strs(raw) -> list:
    try:
        items = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [str(item or "").strip().lower() for item in items if str(item or "").strip()]


def task_block_reason(task: dict, runtime_id: int, *, allow_broadcast: bool = False,
                      engine_uid: str = "", tags=None,
                      disk_blocked: bool = False,
                      disk_block_reason: str = "",
                      selector_blocked: bool | None = None,
                      selector_block_reason: str = "",
                      provider_template_ready=None,
                      check_route: bool = True,
                      check_pool: bool = True) -> ClaimBlock:
    """任务级判定：路由（COALESCE(runtime_id,0)）→ selector → 名单 → 磁盘。

    纯判定、无副作用；``check_route=False`` 供已由 SQL 收窄过候选的通道复用。
    """
    if not task:
        return _block("missing")
    if str(task.get("status") or "") != "queued":
        return _block("state")
    if check_route:
        rid = int(task.get("runtime_id") or 0)
        if rid != int(runtime_id):
            if rid != 0:
                return _block("route", detail=f"task runtime_id={rid}")
            if not (task.get("pool_agent_type") or ""):
                return _block("route", detail="pool task without pool_agent_type")
            if not allow_broadcast and not _json_ids(task.get("pool_engine_ids")) \
                    and not str(task.get("pool_engine_uids") or "").strip():
                return _block("broadcast")
    raw_sel = task.get("pool_selector") or ""
    if selector_blocked is None and raw_sel and tags is not None:
        from src.domains.runtime.engine.service import _selector_blocks_with_tags
        selector_blocked = _selector_blocks_with_tags(raw_sel, tags)
    if selector_blocked:
        log.info(f"claim guard [selector]: engine {runtime_id} mismatch "
                 f"pool_selector={raw_sel} of task {task.get('id')}, skip")
        return _block(selector_block_reason or "selector")
    if disk_blocked:
        return _block(disk_block_reason or "disk")
    allowed_ids = _json_ids(task.get("pool_engine_ids"))
    if check_pool and allowed_ids and int(runtime_id) not in allowed_ids:
        uid = str(engine_uid or "").strip().lower()
        if not (uid and uid in _json_strs(task.get("pool_engine_uids"))):
            return _block("pool", detail=f"pool_engine_ids={allowed_ids}")
    if int(task.get("runtime_id") or 0) == 0 and provider_template_ready is False:
        return _block("provider_template_not_ready")
    return _allow()


def task_claim_block(cursor, runtime_id: int, task_id: str, *,
                     allow_broadcast: bool = False,
                     engine_uid: str = "", tags=None,
                     check_route: bool = True,
                     check_pool: bool = True) -> ClaimBlock:
    """按 task id 读行 + 磁盘判定后调用 :func:`task_block_reason`。

    判定委托给 service 的 ``_disk_guard_blocks`` / ``_selector_guard_blocks``
    包装函数（模块属性在调用时解析）：既有指标与取证日志口径不变，也保留测试对
    这两个守卫的替换缝。
    """
    try:
        row = cursor.execute(
            "SELECT id, status, runtime_id, pool_agent_type, pool_engine_ids, "
            "pool_engine_uids, pool_selector FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    except Exception as exc:  # noqa: BLE001 - 兼容缺列老库，但真读失败必须 fail-closed
        log.debug(f"claim gate: task row full read failed {task_id}: {exc}")
        try:
            # 缺列老库降级：至少拿 id/status/runtime_id 做路由闸，不绕过绑定。
            row = cursor.execute(
                "SELECT id, status, runtime_id FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
            if row:
                row = (row[0], row[1], row[2], "", "", "", "")
        except Exception as exc2:  # noqa: BLE001 - 任务行读失败：拒绝认领
            log.warning(f"claim gate: task row read failed {task_id}: {exc2}")
            return _block("task_read_error",
                          detail="read agent_tasks failed; claim denied (fail-closed)")
    if not row:
        return _block("missing")
    task = {"id": row[0], "status": row[1], "runtime_id": row[2],
            "pool_agent_type": row[3], "pool_engine_ids": row[4],
            "pool_engine_uids": row[5], "pool_selector": row[6]}
    from src.domains.runtime.engine import service as _svc
    disk_blocked = False
    disk_block_reason = ""
    selector_blocked = None
    selector_block_reason = ""
    try:
        disk_blocked = bool(_svc._disk_guard_blocks(cursor, task_id, runtime_id))
    except Exception as exc:  # noqa: BLE001 - 磁盘守卫异常必须 fail-closed
        log.warning(f"claim gate: disk decision failed {task_id}: {exc}")
        disk_blocked = True
        disk_block_reason = "disk_read_error"
    if str(task.get("pool_selector") or "").strip():
        try:
            selector_blocked = bool(
                _svc._selector_guard_blocks(cursor, task_id, runtime_id))
        except Exception as exc:  # noqa: BLE001 - selector 守卫异常必须 fail-closed
            log.warning(f"claim gate: selector decision failed {task_id}: {exc}")
            selector_blocked = True
            selector_block_reason = "selector_read_error"
    if tags is None:
        try:
            from src.domains.runtime.engine.agent_tags import load_engine_tags
            tags = set(load_engine_tags(cursor, runtime_id) or ())
        except Exception:
            tags = None
    if not engine_uid:
        try:
            erow = cursor.execute(
                "SELECT engine_uid FROM agent_runtimes WHERE id=?",
                (runtime_id,)).fetchone()
            engine_uid = (erow[0] or "") if erow else ""
        except Exception:
            engine_uid = ""
    return task_block_reason(
        task, runtime_id, allow_broadcast=allow_broadcast, engine_uid=engine_uid,
        tags=tags, disk_blocked=disk_blocked,
        disk_block_reason=disk_block_reason,
        selector_blocked=selector_blocked,
        selector_block_reason=selector_block_reason,
        check_route=check_route, check_pool=check_pool)
