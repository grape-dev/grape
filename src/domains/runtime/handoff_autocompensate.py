"""完成时点缺交接 → 通用场景自动补派（Issue #5484）。

## 为什么

`handoff_guard` 只做「检测 + 告警」：任务 completed 但既没交下一棒、也没挂
待审核/待澄清时，平台只会通知人。实测（#5430 / #5431 / #5463）这种断链只能靠人工
`a2a redo` 救活，下游永不派发。本模块补上「完成时点的兜底动作」：

- 复用既有 a2a 派发语义（直调 ``a2a_endpoint``，与巡检补偿/rdo 同一条路），按场景
  节点 ``next`` 关系补发下游；
- 补派载荷带 ``compensated_by=auto:{task_id}``（**同时进 context**——a2a 端点只把
  context 落进事件，标记不进 context 就不可审计）；
- 复用规范交棒键 ``handoff:{task_id}:{target_agent}`` 做端点级幂等（真正阻止重复
  派发的是端点对同键/活跃事件的去重）；并在 ``agent_tasks.errors`` 原子预写认领标记
  （``COMPLETED_NO_HANDOFF`` + ``dispatching``）减少同一任务被两条收尾路径同时尝试；
- 开关 ``handoff:auto_compensate``（meta）**默认开**：关掉后只告警不补派
  （``status=disabled``），回退到既有 handoff gate 行为。

## 边界

- 不改任务终态、不阻断收尾；派发失败只落 ``failed`` 标记，剩余交给既有巡检补偿兜底。
- 身份与巡检补偿同口径（托管用户 → 仓库管理员映射）；无托管主体降级
  ``no_identity``，绝不冒用无关个人身份。
- 任何异常都 fail-open：补派是兜底动作，不能把一次正常完成变成失败。
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from src.kernel.config import env_int, log

#: 自动补派开关（meta）。默认开（消除断链），显式写 0/false/no 关闭。
AUTO_COMPENSATE_META = "handoff:auto_compensate"

#: 认领/结果标记：写在 agent_tasks.errors 的结构化条目里（与 handoff_guard 同一套写法）。
COMPLETED_NO_HANDOFF = "COMPLETED_NO_HANDOFF"

#: 进行中/已完成两态算「已认领」，第二次触发直接跳过（幂等）。
#: ``dispatching`` 只在 ``_CLAIM_TTL_SEC`` 内有效（见 ``_claim_is_live``）。
_CLAIMED_STATUSES = ("dispatching", "compensated")

#: ``_try_claim`` 三态返回值：认领成功 / 已有有效认领 / 认领本身写失败。
#: 后两者必须分开——写失败既没派发也没落标记，按 failed 记账才可告警/可重试。
CLAIM_OK = "claimed"
CLAIM_TAKEN = "taken"
CLAIM_ERROR = "error"

#: 补派身份降级/失败等不派发结论
STATUS_COMPENSATED = "compensated"
STATUS_DISABLED = "disabled"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_NO_IDENTITY = "no_identity"

#: 派发最多等这么久（秒）。a2a 端点内部有 to_thread，正常秒级返回；超时按失败记账。
#: B2 数值证据门（见 docs/issue-5490/pending-values.md）：
#: <undecided: 需 a2a 派发 P99 实测>——默认 30 为工程临时上限（超时语义=按失败
#: 记账并告警，偏短会误判失败/重复告警，偏长阻塞请求线程 30s 上限同此值），登记
#: PR 待决策清单。可经 HANDOFF_DISPATCH_TIMEOUT_SEC env 调整。
_DISPATCH_TIMEOUT_SEC = env_int(
    "HANDOFF_DISPATCH_TIMEOUT_SEC", 30,
    why="自动补派派发超时上限（B2 待定值：临时工程占位，见 PR #3058 待决策清单）")

#: ``dispatching`` 认领的有效期（秒）。进程崩溃或 ``_update_marker`` 写失败会让标记
#: 永久停在 dispatching，若不做超时回退，后续触发恒 skipped、补派永久断链。
#: B2 真派生：TTL 必须随派发超时放大——否则运维把
#: HANDOFF_DISPATCH_TIMEOUT_SEC 调大后认领先过期，另一触发可重复派发，去重防线失效。
#: 4x 余量覆盖线程调度/日志落盘抖动；重复派发的最终防线仍是端点规范交棒键去重。
_CLAIM_TTL_SEC = 4 * _DISPATCH_TIMEOUT_SEC


def _rt():
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ 开关


def auto_compensate_enabled() -> bool:
    """自动补派是否开启（meta ``handoff:auto_compensate``，默认开）。

    取值语义与巡检补偿开关一致：``1/true/yes`` 开、``0/false/no`` 关；非法值按关处理
    并告警（fail-fast：配置写错时宁可只告警，也不自动派发）。
    """
    try:
        from src.domains.mgmt.public import meta_value

        raw = str(meta_value(AUTO_COMPENSATE_META) or "").strip()
    except Exception as e:  # noqa: BLE001 - 读开关失败按默认（开）处理，不阻断收尾
        log.warning(f"[handoff-auto] switch read failed: {e}")
        return True
    if not raw:
        return True
    val = raw.lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    log.warning(f"[handoff-auto] invalid switch value {raw!r} → treated as off")
    return False


# ------------------------------------------------------------------ 标记


def _entries(task_id: str) -> list[dict]:
    """读任务 errors 的结构化条目（读失败返回空表，不阻断补派）。"""
    try:
        db, lock = _rt()
        with lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        from src.domains.runtime.engine.transient_retry import parse_task_errors

        parsed = parse_task_errors(row[0] if row else None)
        return [e for e in parsed if isinstance(e, dict)]
    except Exception as e:  # noqa: BLE001 - 标记读失败不阻断补派
        log.warning(f"[handoff-auto] read markers failed task={task_id}: {e}")
        return []


def _append_marker(task_id: str, entry: dict) -> bool:
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error

        _append_task_error(task_id, entry)
        return True
    except Exception as e:  # noqa: BLE001 - 标记写失败只影响幂等，不影响已发生的动作
        log.warning(f"[handoff-auto] append marker failed task={task_id}: {e}")
        return False


def _update_marker(task_id: str, at: str, patch: dict) -> bool:
    """按 ``at`` 定位认领条目并就地更新状态（读-改-写，db_lock 内一步完成）。"""
    try:
        from src.domains.runtime.engine.transient_retry import (
            TASK_ERROR_SLOTS, parse_task_errors)

        db, lock = _rt()
        with lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            entries = parse_task_errors(row[0] if row else None)
            hit = False
            for entry in entries:
                if (isinstance(entry, dict) and entry.get("error_code") == COMPLETED_NO_HANDOFF
                        and str(entry.get("at") or "") == str(at)):
                    entry.update(patch)
                    hit = True
            if hit:
                # 与 _append_task_error 同口径保留最近 TASK_ERROR_SLOTS 条
                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                          (json.dumps(entries[-TASK_ERROR_SLOTS:]), task_id))
                db.commit()
            return hit
    except Exception as e:  # noqa: BLE001 - 更新失败只影响可读状态，动作本身已完成
        log.warning(f"[handoff-auto] update marker failed task={task_id}: {e}")
        return False


def _parse_at(raw) -> Any:
    """标记里的 ``at``（ISO 8601）→ 带时区 datetime；缺失/坏值返回 None。"""
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _claim_is_live(entry: dict) -> bool:
    """认领是否仍然有效：``compensated`` 永久有效，``dispatching`` 只在 TTL 内有效。

    超时回退是崩溃自愈的必需品：进程在派发中途崩溃、或 ``_update_marker`` 写失败时，
    标记会永远停在 dispatching。若无 TTL，后续每次触发都判「已认领」→ 补派永久断链
    （巡检不读该标记，没人会来重置它）。真正的重复派发由端点规范交棒键兜底。
    """
    status = str(entry.get("status") or "")
    if status == STATUS_COMPENSATED:
        return True
    if status not in _CLAIMED_STATUSES:
        return False
    at = _parse_at(entry.get("at"))
    if at is None:
        # 无时间戳无法判龄 → 保守当作仍持有（宁可少派一次，端点幂等键兜底）
        return True
    from datetime import datetime, timezone

    age = (datetime.now(timezone.utc) - at).total_seconds()
    return age < _CLAIM_TTL_SEC


def _claimed(task_id: str) -> bool:
    for entry in _entries(task_id):
        if entry.get("error_code") == COMPLETED_NO_HANDOFF and _claim_is_live(entry):
            return True
    return False


def _try_claim(task_id: str, entry: dict) -> str:
    """原子认领：在 db_lock 内重读-判-写，返回 ``CLAIM_OK`` / ``CLAIM_TAKEN`` / ``CLAIM_ERROR``。

    两条收尾路径可能同时通过外层 ``_claimed`` 快判；这里再做一次「读-判-写」，
    保证同一时刻只有一条能写入认领标记（进程内并发；跨进程仍以端点幂等键为准）。

    「已有有效认领」与「认领写失败」必须分开返回：写失败时既没派发、也没落任何标记，
    若并入 TAKEN，调用方会记 ``already_compensated``，而 deploy 告警只消费 ``failed``
    → 补派断链被静默。写失败按 failed 记账才能告警且可重试。
    """
    try:
        from src.domains.runtime.engine.transient_retry import (
            TASK_ERROR_SLOTS, parse_task_errors)

        db, lock = _rt()
        with lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            entries = parse_task_errors(row[0] if row else None)
            for existing in entries:
                if (isinstance(existing, dict)
                        and existing.get("error_code") == COMPLETED_NO_HANDOFF
                        and _claim_is_live(existing)):
                    return CLAIM_TAKEN
            entries.append(entry)
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(entries[-TASK_ERROR_SLOTS:]), task_id))
            db.commit()
            return CLAIM_OK
    except Exception as e:  # noqa: BLE001 - 认领写失败按 failed 记账（可重试），不吞成 skipped
        log.warning(f"[handoff-auto] atomic claim failed task={task_id}: {e}")
        return CLAIM_ERROR


def _observe(result: str) -> None:
    try:
        from src.kernel.handoff_metrics import observe_compensation

        observe_compensation(result)
    except Exception as e:  # noqa: BLE001 - 指标失败不影响补派结论
        log.warning(f"[handoff-auto] observe failed: {e}")


def _record_outcome(task_id: str, status: str, **extra) -> bool:
    """落「完成时点缺交接」结果标记 + 指标（A13：补派 outcome 必须可巡检）。

    同一任务同一结论只记一次：两条收尾路径/重复触发（例如无托管身份每次都会重走
    ``no_identity`` 分支）不得把指标刷大，errors 里也不堆同义条目（QA 复审判断项）。
    """
    if any(e.get("error_code") == COMPLETED_NO_HANDOFF
           and str(e.get("status") or "") == status for e in _entries(task_id)):
        return True
    entry = {"error_code": COMPLETED_NO_HANDOFF, "at": _now_iso(), "status": status}
    entry.update(extra)
    ok = _append_marker(task_id, entry)
    _observe("idempotent" if extra.get("idempotent") else status)
    return ok


# ------------------------------------------------------------------ 规划


def _repo_full(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import from_repo_key

        return from_repo_key(repo_key) or repo_key
    except Exception as e:  # noqa: BLE001 - 只影响载荷拼装
        log.warning(f"[handoff-auto] repo_full fallback repo={repo_key}: {e}")
        return repo_key


def _conclusion_snippet(result_text: Any, limit: int = 300) -> str:
    """原任务结论摘要（优先结构化 conclusion，其次整段截断）——下游需要上游结论。"""
    raw = str(result_text or "").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            text = str(data.get("conclusion") or data.get("issue_summary") or "").strip()
            if text:
                raw = text
    except (ValueError, TypeError):
        pass
    return raw[:limit]


def _issue_mode(repo_key: str, ident: str) -> dict:
    """从 issue 行恢复派发模式字段（子任务链）；读不到按普通链。"""
    try:
        db, lock = _rt()
        with lock:
            row = db.cursor().execute(
                "SELECT is_subtask_mode, parent_issue_id, carried_context FROM issue "
                "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                (repo_key, ident)).fetchone()
    except Exception as e:  # noqa: BLE001 - 模式缺失按普通链（不影响主目标）
        log.warning(f"[handoff-auto] issue mode read failed repo={repo_key} #{ident}: {e}")
        return {"is_subtask_mode": False, "parent_issue": "", "carried_context": {}}
    if not row:
        return {"is_subtask_mode": False, "parent_issue": "", "carried_context": {}}
    mode = {"is_subtask_mode": bool(int(row[0] or 0)),
            "parent_issue": str(row[1] or "").strip(),
            "carried_context": {}}
    raw = row[2]
    if raw:
        try:
            ctx_json = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(ctx_json, dict):
                mode["carried_context"] = ctx_json
        except (ValueError, TypeError):
            pass
    if mode["is_subtask_mode"] and not mode["parent_issue"]:
        raise ValueError("子任务模式但 parent_issue 缺失")
    return mode


def resolve_identity(repo_key: str) -> dict | None:
    """补派身份（与巡检补偿 D14 同口径）：托管用户 → 仓库管理员映射 → 无主体。"""
    try:
        from src.domains.mgmt import public as mgmt_public

        uid = mgmt_public.managed_repo_host_user(repo_key)
        if uid:
            return {"id": str(uid), "auth_type": "jwt", "username": f"host-user-{uid}"}
        uid = mgmt_public.repo_admin_user_id(repo_key)
        if uid:
            return {"id": str(uid), "auth_type": "jwt", "username": f"managed-user-{uid}"}
    except Exception as e:  # noqa: BLE001 - 身份解析失败按无主体降级（绝不冒用）
        log.warning(f"[handoff-auto] identity resolve failed repo={repo_key}: {e}")
    return None


def build_dispatch_request(task: dict, report: dict, marker: str,
                           idempotency_key: str, user: dict) -> dict:
    """组装 a2a 派发请求（载荷 + 目标棒 + 幂等键 + 身份）。"""
    repo_key = str(task.get("repo_key") or "")
    ident = str(report.get("issue_number") or "").lstrip("#")
    target = str(report.get("target_agent") or "").strip()
    repo_full = _repo_full(repo_key)
    task_id = str(task.get("id") or "")
    snippet = _conclusion_snippet(task.get("result_text"))
    context = (
        f"缺交接自动补派[compensated_by={marker}]：原任务 {task_id}"
        f"（节点 {report.get('node') or task.get('agent_type') or '-'}）"
        f"已自报完成但没有交下一棒，平台按场景 next 关系补派 {target}。"
        + (f"上游结论：{snippet}" if snippet else "")
    )
    payload: dict = {
        "repository": repo_full,
        "account": repo_full.split("/", 1)[0],
        "issue_number": ident,
        "pr_number": "",
        # a2a 端点只把 context 落进事件——标记必须在 context 里可审计。
        "context": context,
        "compensated_by": marker,
        "idempotency_key": idempotency_key,
        "redispatch_mode": "auto",
        "redispatch_of": task_id,
    }
    try:
        payload.update(_issue_mode(repo_key, ident))
    except ValueError as e:
        raise ModeUnrecoverable(str(e)) from e
    try:
        seq = int(task.get("event_seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    return {
        "agent": target,
        "payload": payload,
        "idempotency_key": idempotency_key,
        "user": user,
        "source_event_seq": seq,
    }


class ModeUnrecoverable(Exception):
    """子任务模式的父单信息缺失——数据不自愈，补派放弃（交巡检/人工）。"""


# ------------------------------------------------------------------ 派发


def _run_awaitable(coro_factory):
    """同步语境跑 a2a 协程：当前线程无事件循环就 asyncio.run，否则借独立线程。"""
    import asyncio

    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False
    if not in_loop:
        return asyncio.run(coro_factory())

    box: dict = {}

    def _worker():
        try:
            box["res"] = asyncio.run(coro_factory())
        except Exception as e:  # noqa: BLE001 - 交回调用线程抛
            box["err"] = e

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(_DISPATCH_TIMEOUT_SEC)
    if "err" in box:
        raise box["err"]
    if "res" not in box:
        raise TimeoutError(f"a2a dispatch timed out after {_DISPATCH_TIMEOUT_SEC}s")
    return box["res"]


#: 端点「交棒已发生」类结构化跳过（不是机器失败）。按 a2a 响应字段判定，
#: 不再依赖自由文本子串（文案一变就会把已派发误记 failed，而 failed 才是告警口径）。
_IDEMPOTENT_SKIP_KINDS = frozenset({
    "duplicate_handoff", "duplicate_a2a", "duplicate_key", "duplicate_fingerprint",
    "active_dispatch", "downstream_running", "cross_channel_active", "queued",
})


def _response_to_dict(res):
    """把 a2a 端点响应统一成 dict（成功返回 dict，跳过/幂等命中返回 JSONResponse）。"""
    if isinstance(res, dict):
        return res
    body = getattr(res, "body", None)
    if isinstance(body, (bytes, bytearray, memoryview)):
        try:
            body = bytes(body).decode("utf-8")
        except Exception:  # noqa: BLE001 - 无法解码按未知响应失败
            return {"ok": False, "error": "unexpected_response"}
    if isinstance(body, str):
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return {"ok": False, "error": "unexpected_response"}
        if isinstance(parsed, dict):
            return parsed
    return {"ok": False, "error": "unexpected_response"}


def dispatch_via_a2a(request: dict):
    """默认派发适配器：直调既有 a2a 端点（与 a2a redo / 巡检补偿同一条路）。

    端点成功路径返回 dict，跳过/幂等命中返回 ``JSONResponse``；统一解码成 dict，
    让上层按结构化字段（skipped/idempotent/handoff_result）分桶。
    """
    from src.domains.runtime.routes.webhook import A2AHandoffBody, a2a_endpoint

    body = A2AHandoffBody(
        agent=request["agent"], payload=request["payload"],
        idempotency_key=request["idempotency_key"],
        source_event_seq=request.get("source_event_seq") or 0,
    )

    async def _call():
        return await a2a_endpoint(None, body, request.get("user"))

    return _response_to_dict(_run_awaitable(_call))


def auto_compensate_missing_handoff(
        task: dict, report: dict, *,
        dispatcher: Callable[[dict], Any] | None = None,
        identity: dict | None = None) -> dict:
    """完成时点缺交接 → 自动补派下游（幂等、可关闭、失败不阻断收尾）。

    返回：``{status, reason, marker, target_agent, idempotency_key, detail}``。
    status ∈ compensated / disabled / skipped / failed / not_applicable / no_identity。
    """
    out: dict = {"status": STATUS_NOT_APPLICABLE, "reason": "", "marker": "",
                 "target_agent": "", "idempotency_key": "", "detail": ""}
    task_id = str((task or {}).get("id") or "")
    target = str((report or {}).get("target_agent") or "").strip()
    out["target_agent"] = target

    if not task_id:
        out["reason"] = "no_task"
        return out
    if str((report or {}).get("status") or "") != "missing" or not target:
        out["reason"] = "no_handoff_obligation"
        return out

    marker = f"auto:{task_id}"
    out["marker"] = marker

    # ① 开关：关闭 → 只告警。仍落一条 COMPLETED_NO_HANDOFF 标记，供 obs
    #    completed-no-handoff 规则统计（开关状态不改变「完成时点缺交接」的事实）。
    if not auto_compensate_enabled():
        if not _claimed(task_id) and not any(
                e.get("error_code") == COMPLETED_NO_HANDOFF for e in _entries(task_id)):
            _record_outcome(task_id, STATUS_DISABLED, marker=marker, target=target)
        out["status"] = STATUS_DISABLED
        out["reason"] = "switch_off"
        return out

    # ② 幂等：同一任务已认领/已补派 → 直接跳过（并发双触发只派一次）
    if _claimed(task_id):
        _observe(STATUS_SKIPPED)
        out["status"] = STATUS_SKIPPED
        out["reason"] = "already_compensated"
        out["idempotency_key"] = _existing_key(task_id)
        return out

    # ③ 身份：无托管主体不冒用（与巡检补偿同口径）
    user = identity if identity is not None else resolve_identity(str(task.get("repo_key") or ""))
    if not user:
        _record_outcome(task_id, STATUS_NO_IDENTITY, marker=marker, target=target)
        out["status"] = STATUS_NO_IDENTITY
        out["reason"] = "auth_unavailable"
        return out

    # ④ 幂等键：规范交棒键（端点唯一索引语义；空键不可幂等 → 直接放弃）。
    #    派生单源在 src.api.patrol（与巡检补偿同一函数），函数内引用避免 runtime→api
    #    模块级依赖（check-arch R5 只管 kernel/domains 模块环，这里仍保持无环）。
    try:
        from src.api.patrol import handoff_idempotency_key

        idem_key = handoff_idempotency_key(task_id, target)
    except Exception as e:  # noqa: BLE001 - 键派生失败（缺 task/target）不派发
        out["status"] = STATUS_FAILED
        out["reason"] = "idempotency_key_unavailable"
        out["detail"] = str(e)
        return out
    out["idempotency_key"] = idem_key

    try:
        request = build_dispatch_request(task, report, marker, idem_key, user)
    except ModeUnrecoverable as e:
        _record_outcome(task_id, STATUS_SKIPPED, marker=marker, target=target,
                        detail=str(e))
        out["status"] = STATUS_SKIPPED
        out["reason"] = "mode_unrecoverable"
        out["detail"] = str(e)
        return out

    # ⑤ 原子认领（读-判-写在同一 db_lock 内，避免两条收尾路径都通过 _claimed 后
    #    各写一次 dispatching）；认领本身写失败 → 按 failed 记账允许下次重试。
    #    重复派发的最终防线仍是端点规范交棒键去重，认领标记只减少并发重复尝试。
    at = _now_iso()
    claim = _try_claim(task_id, {"error_code": COMPLETED_NO_HANDOFF, "at": at,
                                 "status": "dispatching", "marker": marker,
                                 "target": target, "idempotency_key": idem_key})
    if claim == CLAIM_TAKEN:
        _observe(STATUS_SKIPPED)
        out["status"] = STATUS_SKIPPED
        out["reason"] = "already_compensated"
        out["idempotency_key"] = _existing_key(task_id)
        return out
    if claim == CLAIM_ERROR:
        # 认领写失败：既没派发、也没有任何标记 → 必须落 failed（deploy 告警只消费
        # failed 分桶，归到 skipped 会让补派断链静默），并留给下一次触发/巡检重试。
        _record_outcome(task_id, STATUS_FAILED, marker=marker, target=target,
                        reason="claim_write_failed")
        out["status"] = STATUS_FAILED
        out["reason"] = "claim_write_failed"
        out["detail"] = "claim marker write failed (retryable)"
        log.warning(f"[handoff-auto] claim write failed task={task_id} "
                    f"target={target} → recorded failed")
        return out

    fn = dispatcher or dispatch_via_a2a
    try:
        res = fn(request)
    except Exception as e:  # noqa: BLE001 - 派发失败不改终态、不抛给收尾
        _update_marker(task_id, at, {"status": STATUS_FAILED, "detail": str(e)[:300]})
        _observe(STATUS_FAILED)
        log.warning(f"[handoff-auto] dispatch failed task={task_id} target={target}: {e}")
        out["status"] = STATUS_FAILED
        out["reason"] = "dispatch_error"
        out["detail"] = str(e)
        return out

    res = _response_to_dict(res)
    # 端点成功路径回 ``{status: ok, handoff_result: ok, seq: N}``（无顶层 ``ok`` 键）；
    # fake/跨流水线适配器可能回 ``{ok: True}``。两者都算派发成功，避免把正常补派
    # 误分桶成 idempotent（会让 compensated/idempotent 指标口径失真）。
    ok = (res.get("ok") is True
          or (str(res.get("status") or "") == "ok"
              and res.get("handoff_result") == "ok"))
    if not ok:
        # 端点「交棒已发生」类跳过不是机器失败：说明原生交棒/人工 a2a 或本键先到，
        # 正确分桶是 idempotent（与巡检补偿同口径）。只认结构化字段，不匹配文案。
        _skip = str(res.get("skipped") or res.get("error") or "")
        _dup = (bool(res.get("idempotent"))
                or res.get("handoff_result") == "ok"
                or _skip in _IDEMPOTENT_SKIP_KINDS)
        detail = str(res.get("error") or res.get("skipped")
                     or res.get("reason") or res.get("message") or "not_ok")
        if _dup:
            _update_marker(task_id, at, {"status": STATUS_COMPENSATED,
                                         "idempotent": True, "detail": detail[:300]})
            _observe("idempotent")
            out["status"] = STATUS_COMPENSATED
            out["reason"] = "idempotent_hit"
            out["detail"] = detail
            return out
        _update_marker(task_id, at, {"status": STATUS_FAILED, "detail": detail[:300]})
        _observe(STATUS_FAILED)
        out["status"] = STATUS_FAILED
        out["reason"] = "dispatch_rejected"
        out["detail"] = detail
        return out

    idem_hit = bool(res.get("idempotent"))
    _update_marker(task_id, at, {"status": STATUS_COMPENSATED,
                                 "idempotent": idem_hit})
    _observe("idempotent" if idem_hit else STATUS_COMPENSATED)
    out["status"] = STATUS_COMPENSATED
    out["reason"] = "idempotent_hit" if idem_hit else "dispatched"
    log.info(f"[handoff-auto] compensated repo={task.get('repo_key')} "
             f"issue=#{report.get('issue_number')} task={task_id} target={target} "
             f"marker={marker} idem_hit={idem_hit}")
    return out


def _existing_key(task_id: str) -> str:
    for entry in _entries(task_id):
        if entry.get("error_code") == COMPLETED_NO_HANDOFF and entry.get("idempotency_key"):
            return str(entry.get("idempotency_key"))
    return ""


def compensate_after_alert(task: dict, report: dict, miss: dict | None) -> bool:
    """告警已升级（第二次命中 / 流结束）→ 发起自动补派。

    只在这两种「完成时点已定案」的时机补派：第一次缺交接仍留给 agent 自己补动作
    （端点给 ``handoff_required`` 引导），此时补派会抢走本应由 agent 做的交棒。
    返回是否发起。
    """
    miss = miss or {}
    if not miss.get("should_alert") and not miss.get("alerted"):
        return False
    return start_auto_compensation(task, report)


def start_auto_compensation(task: dict, report: dict) -> bool:
    """生产接线入口：后台线程执行补派，不阻塞任务收尾（60s 窗口内完成）。

    幂等由 ``auto_compensate_missing_handoff`` 的认领标记保证，线程间并发安全。
    返回是否真的发起了后台尝试（开关关闭/判定不符时返回 False，调用方不必关心）。
    """
    # 开关关闭也照样进线程：由 auto_compensate_missing_handoff 记 disabled 标记后返回
    # （obs completed-no-handoff 计数与开关无关——缺交接是事实，开关只决定是否补派）。
    if str((report or {}).get("status") or "") != "missing":
        return False

    def _run():
        try:
            auto_compensate_missing_handoff(task, report)
        except Exception as e:  # noqa: BLE001 - 后台线程异常只能落日志
            log.warning(f"[handoff-auto] background compensate crashed "
                        f"task={(task or {}).get('id')}: {e}")

    threading.Thread(target=_run, name="handoff-auto-compensate", daemon=True).start()
    return True