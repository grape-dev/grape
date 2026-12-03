"""自报完成交接校验（handoff guard）：任务自报成功时判定「交接三出口」。

## 为什么需要

任务 `completed` 但既没交下一棒、也没挂待审核/待澄清 → 链路静默停摆，看板只有
「进行中」，没人知道该谁接。A2A 链路巡检器（`src/api/patrol.py`）是 10 分钟后的
拉模型兜底；本模块把同一套判据提前到**自报那一刻**，通过 `POST /api/tasks/complete`
的响应把「该敲的命令 + 引导语」塞回给 agent，让它自己补上交接，而不是等巡检兜底。

## 判定单源（与巡检同口径，避免提示与补偿互相矛盾）

- **义务**：任务所属场景节点 `handoff='a2a'` 且 `next` 不是终点。
  `handoff='complete'` / `next='done'` 的末节点**不要求**交接——`auto_finalize`
  会自己收尾；若要求它挂 `pending_review`，自动结单首判即 `noop:pending_review`，
  全平台自动结单会大面积失效（这是本功能最大的影响面红线）。
- **智能推荐任务不要求交接**：源事件 payload 带 `scene_recommend` 时，交棒由平台
  在任务收尾后补建 a2a_event（`_redispatch_vod_after_recommend`），agent 没有
  交接动作。按普通节点判会在流结束瞬间必然缺失（事件晚约 1 秒落库）→ 每单误报。
  跳过只作用于 agent 侧义务，推荐后始终没有重派的异常仍由巡检确认窗兜底。
- **出口（满足任一即算交接完成）**：
  1. `a2a`：本任务源事件之后，同 issue 出现 `a2a_event` / `cross_scene_handoff`
     事件（排队态 `status=queued` 也是事件行，算已交）；
  2. `pending_review`：issue.status 已是 `pending_review`；
  3. `awaiting_input`：issue.status 已是 `awaiting_input`。

## 两步闸门（本模块的写行为）

- **第一次**缺交接的自报：仅在客户端版本 ≥ finish 闸门门槛（`client_version_ok`）时
  才拒绝——不写 self_reported、任务留在 running，响应用新增字段
  `handoff_required=true` 表达（既有 `ok`/`self_reported` 语义不翻转，A14）；
  老客户端维持原有「接受自报 + 附引导块」行为，靠流结束那一关兜底告警。
- **第二次**仍缺（再自报一次，或引擎流结束）：给 Issue 归属人发固定告警，
  然后照常收尾（放行完成）。

副作用边界：只在 `agent_tasks.errors` 里记 `HANDOFF_MISSING`/`HANDOFF_ALERTED`
结构化条目并发一条通知——本模块不改任务终态、不改 issue 状态、不派发、不重跑；
告警标记在**通知成功之后**才落库（失败可重试）。「完成时点自动补派下游」是独立动作，
在 `handoff_autocompensate`（Issue #5484，默认开、可关），由两条完成路径在告警
升级后调用。
任何判定失败（场景解析不到、节点不在流水线、库读异常、ident 非流水线单号）
一律 fail-open 返回 `not_required`——宁可漏提示，不可对正常单喊话。
"""

from __future__ import annotations

import json
from typing import Any

from src.kernel.config import log
from src.kernel.issue_ident import (
    is_actionable_issue_number,
    normalize_issue_ident,
)

# 交接三出口（顺序即引导语里的推荐顺序）
HANDOFF_EXIT_A2A = "a2a"
HANDOFF_EXIT_PENDING_REVIEW = "pending_review"
HANDOFF_EXIT_AWAITING_INPUT = "awaiting_input"
HANDOFF_EXITS = (
    HANDOFF_EXIT_A2A,
    HANDOFF_EXIT_PENDING_REVIEW,
    HANDOFF_EXIT_AWAITING_INPUT,
)

# 交棒类事件（a2a_event 含排队态；cross_scene_handoff 是跨场景交办审计事件）
_HANDOFF_EVENT_TYPES = ("a2a_event", "cross_scene_handoff")

# issue.status 里代表「等用户」的两个暂停态（不是停滞，直接算交接完成）
_WAITING_STATUSES = (HANDOFF_EXIT_PENDING_REVIEW, HANDOFF_EXIT_AWAITING_INPUT)

# 结果状态
STATUS_NOT_REQUIRED = "not_required"
STATUS_OK = "ok"
STATUS_MISSING = "missing"

# 缺交接自报的「第二次」升级（写 agent_tasks.errors 结构化条目，不新增列/状态）
HANDOFF_MISSING_CODE = "HANDOFF_MISSING"
HANDOFF_ALERTED_CODE = "HANDOFF_ALERTED"
ESCALATE_AT = 2


def _rt():
    """runtime 域连接（issue/events/agent_tasks 归 runtime；三库拓扑专用句柄）。"""
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def _issue_ident(issue_id: Any) -> str:
    """任务 issue_id → 可查 issue 表的号码；伪 ID（`#pr_...`）与空值返回 ''。"""
    ident = normalize_issue_ident(issue_id)
    if not ident or not is_actionable_issue_number(ident):
        return ""
    return ident


def _read_issue(repo_key: str, ident: str):
    """读 issue 行（id/status/scene_id/issue_number）；读不到返回 None。"""
    db, lock = _rt()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, scene_id, issue_number FROM issue "
            "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, ident),
        )
        return c.fetchone()


def resolve_node(repo_key: str, scene_id: str, agent_type: str) -> dict:
    """按 issue 绑定场景解析任务所属节点（id/tag 双匹配）；解析不到返回 {}。"""
    try:
        from src.domains.mgmt.public import get_pipeline_config  # 跨域走 owner public

        cfg = get_pipeline_config(scene_id or "default", repo_key=repo_key) or {}
        for node in cfg.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            names = ((node.get("id") or "").strip(), (node.get("tag") or "").strip())
            if agent_type and agent_type in names:
                return node
    except Exception as e:  # noqa: BLE001 - fail-open：场景解析失败不阻断自报
        log.warning(f"[handoff-guard] resolve node failed repo={repo_key} "
                    f"scene={scene_id} agent={agent_type}: {e}")
    return {}


def _obligation_of(node: dict) -> tuple[str, str]:
    """节点 → (目标 agent, 不要求交接的原因)。目标为空即无交接义务。"""
    handoff = (node.get("handoff") or "").strip().lower()
    nxt = (node.get("next") or "").strip()
    if handoff != "a2a":
        # 末节点（complete）/ 历史场景未配 handoff：不要求交接
        return "", f"node_handoff_{handoff or 'none'}"
    if nxt in ("", "done"):
        return "", "node_terminal"
    return nxt, ""


def _handoff_event_exists(repo_key: str, ident: str, event_seq: int) -> bool:
    """本任务源事件之后是否已出现交棒事件（seq 单调，天然排除历史事件）。"""
    db, lock = _rt()
    with lock:
        c = db.cursor()
        if event_seq > 0:
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? "
                "AND event_type IN (?,?) AND seq>? LIMIT 1",
                (repo_key, f"#{ident}", _HANDOFF_EVENT_TYPES[0],
                 _HANDOFF_EVENT_TYPES[1], event_seq),
            )
            return c.fetchone() is not None
    return False


def _scene_recommend_event(repo_key: str, event_seq: int) -> bool:
    """本任务的源事件是否是智能推荐派发（平台代交棒，agent 无交接义务）。

    智能推荐任务只负责判定 scene_id，任务收尾后平台在
    `_redispatch_vod_after_recommend` 里补建 a2a_event。要求 agent 自己交棒会在
    流结束那一刻必然缺失（事件通常晚约 1 秒落库），即每单固定误报。
    推荐完成但始终没有重派的异常仍由巡检确认窗兜底，这里只跳过 agent 侧义务。
    """
    if event_seq <= 0:
        return False
    try:
        db, lock = _rt()
        with lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE repo_key=? AND seq=?",
                      (repo_key, int(event_seq)))
            row = c.fetchone()
        raw = row[0] if row else None
        if not raw:
            return False
        payload = json.loads(raw) if isinstance(raw, str) else raw
        return bool(isinstance(payload, dict) and payload.get("scene_recommend"))
    except Exception as e:  # noqa: BLE001 - 读不到标记按旧口径判定（不静默放宽）
        log.warning(f"[handoff-guard] scene_recommend flag read failed "
                    f"repo={repo_key} seq={event_seq}: {e}")
        return False


def _parse_dt_safe(value):
    """容错时间解析（ISO/空格分隔/带时区）——只在无 event_seq 的兜底路径用。"""
    if not value:
        return None
    from datetime import datetime, timezone

    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# 兜底扫描的工作集上限：events 只有流水线段事件（a2a / cross_scene），
# 单 issue 全生命周期的段事件数 = 场景节点数 × 轮次。对活跃场景的实测统计：
# 节点数最大 5、均值 4.6，因此 50 相当于「单 issue 走满 10 轮流水线」仍未截断，
# 不会把真实交棒漏在窗口外；调大只增加 Python 侧过滤的行数，不影响正确性。
_HANDOFF_EVENT_SCAN_LIMIT = 50


def _handoff_event_since(repo_key: str, ident: str, since) -> bool:
    """无 event_seq 时的兜底：解析最近一批交棒事件时间，晚于 since 即命中。"""
    if since is None:
        return False
    db, lock = _rt()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT created_at FROM events WHERE repo_key=? AND issue_id=? "
            "AND event_type IN (?,?) ORDER BY seq DESC LIMIT ?",
            (repo_key, f"#{ident}", _HANDOFF_EVENT_TYPES[0], _HANDOFF_EVENT_TYPES[1],
             _HANDOFF_EVENT_SCAN_LIMIT),
        )
        rows = c.fetchall() or []
    for (created,) in rows:
        dt = _parse_dt_safe(created)
        if dt is not None and dt >= since:
            return True
    return False


def _commands(repo_key: str, ident: str, target_agent: str) -> list[str]:
    """三条出口的可执行命令模板（环境变量为 agent 工位已注入的约定变量）。"""
    try:
        from src.kernel.repo_key import from_repo_key

        repo_full = from_repo_key(repo_key) or ""
    except Exception as e:  # noqa: BLE001 - 只用于拼提示命令，取不到就留空
        log.debug(f"[handoff-guard] repo_full failed repo={repo_key}: {e}")
        repo_full = ""
    a2a = (  # noqa: UP031 - shell 命令模板，%s 是给 agent 的占位符
        'grape a2a handoff --json \'{"agent":"%s","payload":'
        '{"repository":"%s","account":"${ACCOUNT:-$BOT_USERNAME}",'
        '"issue_number":%s,"context":"<本次结论一句话>"}}\' --json-out'
    ) % (target_agent or "<下一棒>", repo_full, ident)
    pending = (
        'grape issues pending-review --issue_id "$GRAPE_ISSUE_ID" '
        '--json \'{"review_points":"<需要人确认的点>"}\''
    )
    awaiting = (
        'grape issues awaiting-input --issue_id "$GRAPE_ISSUE_ID" '
        '--json \'{"questions":"<需要用户回答的问题>"}\''
    )
    return [a2a, pending, awaiting]


def _guidance(repo_key: str, ident: str, target_agent: str, node_id: str) -> str:
    return (
        f"[交接校验] 本任务（节点 {node_id or '-'}，下一棒 {target_agent}）已自报成功，"
        "但没有检测到任何交接动作。流水线的下一棒不会自己启动，直接结束 = 这条链停在这里。\n"
        "结束前必须完成下面三选一：\n"
        f"  1) 交下一棒（推荐）：调用 grape a2a handoff，agent={target_agent}；\n"
        "     若返回 skipped（下游在跑/门禁拦截），不要重试，直接做 2)。\n"
        "  2) 挂待审核：grape issues pending-review，说明为什么需要人来决定是否继续；\n"
        "  3) 挂待澄清：grape issues awaiting-input，写清需要用户回答什么才能继续。\n"
        "如果你认为本次确实没有任何要交接的后续工作，用 2) 挂待审核并写清原因。\n"
        "现在不要结束本次会话，先执行上面其中一条命令。"
    )


def check_task_handoff(task: dict, *, event_seq: int | None = None) -> dict:
    """判定一次自报完成是否已交接。返回结构化报告（供端点响应与测试复用）。

    task 需含：repo_key / agent_type / issue_id / event_seq / started_at（可选）。
    返回键：status（not_required/ok/missing）、reason、node、target_agent、
    issue_number、commands、guidance。
    """
    report: dict = {
        "status": STATUS_NOT_REQUIRED,
        "reason": "",
        "node": "",
        "target_agent": "",
        "issue_number": 0,
        "commands": [],
        "guidance": "",
    }
    try:
        repo_key = (task.get("repo_key") or "").strip()
        agent_type = (task.get("agent_type") or "").strip()
        ident = _issue_ident(task.get("issue_id"))
        report["node"] = agent_type
        if not repo_key or not agent_type or not ident:
            report["reason"] = "no_issue_binding"   # PR 订阅伪单 / autopilot / 无绑定
            return report
        report["issue_number"] = int(ident) if ident.isdigit() else 0

        row = _read_issue(repo_key, ident)
        if not row:
            report["reason"] = "issue_missing"
            return report
        status = (row[1] or "").strip()
        scene_id = (row[2] or "").strip()
        if status in ("completed", "cancelled", "failed"):
            report["reason"] = f"issue_terminal:{status}"
            return report
        if status in _WAITING_STATUSES:
            report["status"] = STATUS_OK
            report["reason"] = f"issue_waiting:{status}"
            return report

        seq = int(event_seq if event_seq is not None
                  else (task.get("event_seq") or 0) or 0)
        if _scene_recommend_event(repo_key, seq):
            # 智能推荐任务：交棒由平台在任务收尾后补建（见 _scene_recommend_event）。
            report["reason"] = "scene_recommend_platform_handoff"
            return report

        node = resolve_node(repo_key, scene_id, agent_type)
        if not node:
            report["reason"] = "node_unresolved"
            return report
        target_agent, skip_reason = _obligation_of(node)
        if not target_agent:
            report["reason"] = skip_reason
            return report
        report["target_agent"] = target_agent

        if _handoff_event_exists(repo_key, ident, seq):
            report["status"] = STATUS_OK
            report["reason"] = "a2a_event"
            return report
        # 双口径兜底：seq 单调是主判据；任务源 seq 缺失/异常（外部上报、历史数据）时
        # 再用「事件创建时间晚于任务开始」判一次，避免把真交接误报成缺失。
        if _handoff_event_since(
                repo_key, ident,
                _parse_dt_safe(task.get("started_at") or task.get("created_at"))):
            report["status"] = STATUS_OK
            report["reason"] = "a2a_event_since_start"
            return report

        report["status"] = STATUS_MISSING
        report["reason"] = "no_handoff"
        report["commands"] = _commands(repo_key, ident, target_agent)
        report["guidance"] = _guidance(repo_key, ident, target_agent, agent_type)
        return report
    except Exception as e:  # noqa: BLE001 - fail-open：判定异常绝不阻断自报完成
        log.warning(f"[handoff-guard] check failed task={task.get('id')}: {e}")
        report["status"] = STATUS_NOT_REQUIRED
        report["reason"] = "error"
        return report


def guard_context_from_task(task: dict) -> dict:
    """agent_tasks 行 → check_task_handoff 需要的轻量上下文（端点/巡检共用）。"""
    return {
        "id": task.get("id") or "",
        "repo_key": task.get("repo_key") or "",
        "agent_type": task.get("agent_type") or "",
        "issue_id": task.get("issue_id") or "",
        "event_seq": task.get("event_seq") or 0,
        "started_at": task.get("started_at") or "",
        "created_at": task.get("created_at") or "",
    }


def event_detail_url(task: dict) -> str:
    """任务 → 事件详情页深链（前端路由 #event/<seq>）。

    前端是 hash 路由，且**仓库必须放在路径里**：/app/<owner>/<repo>/#event/<seq>
    （/grape/ 是官网静态站，/app/... 才是平台壳；只给 #event/<seq> 会被登录/仓库上下文
    吞掉，落到工作台首页）。

    基址优先级：meta `web_base_url`（平台对外的 Web 入口）→ 任务的 server_url
    **且必须是公网地址**。server_url 的语义是 agent 回连地址，本机引擎可能是
    `127.0.0.1:<port>`；这种地址给 IM 用户点开必然不可达，宁可留空不给按钮。
    """
    seq = int((task or {}).get("event_seq") or 0)
    if seq <= 0:
        return ""
    base = _public_base()
    if not base:
        candidate = str((task or {}).get("server_url") or "").strip().rstrip("/")
        base = candidate if _is_public_base(candidate) else ""
    if not base:
        return ""
    owner, repo = "", ""
    try:
        from src.kernel.repo_key import split_owner_repo

        owner, repo = split_owner_repo(str((task or {}).get("repo_key") or ""))
    except Exception:  # noqa: BLE001 - 只影响链接，不影响告警
        pass
    if not owner or not repo:
        return ""
    from urllib.parse import quote

    return f"{base}/app/{quote(owner)}/{quote(repo)}/#event/{seq}"


def _public_base() -> str:
    """平台对外 Web 基址（meta web_base_url，管理员配置；未配置返回空）。"""
    try:
        from src.domains.mgmt.public import meta_value

        base = str(meta_value("web_base_url") or "").strip().rstrip("/")
        return base if _is_public_base(base) else ""
    except Exception:  # noqa: BLE001 - 配置读失败只影响链接
        return ""


def _is_public_base(base: str) -> bool:
    """http(s) 且非回环/私网/未指定地址——IM 用户点得开的基址。"""
    if not base or not base.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(base).hostname or "").lower()
    except Exception:  # noqa: BLE001 - 解析失败按不可用处理
        return False
    if not host or host in ("localhost", "0.0.0.0", "::1", "[::1]"):
        return False
    if host.startswith("127.") or host.startswith("10.") or host.startswith("192.168."):
        return False
    if host.startswith("172."):
        try:
            second = int(host.split(".")[1])
            if 16 <= second <= 31:
                return False
        except (IndexError, ValueError):
            return False
    return True


def gate_active(client_version) -> bool:
    """两步闸门是否对该客户端生效：复用 finish 闸门的版本门（单源，不另起一套）。"""
    try:
        from src.domains.runtime.engine.node_artifacts import client_version_ok

        return bool(client_version_ok(str(client_version or "")))
    except Exception as e:  # noqa: BLE001 - 版本门不可判定按旧客户端处理
        log.debug(f"[handoff-guard] gate version check skipped: {e}")
        return False


def register_missing_handoff(task: dict, alert_at: int = ESCALATE_AT) -> dict:
    """记一次「自报完成但缺交接」，返回 {attempt, should_alert, alerted}。

    计数落在 agent_tasks.errors 的结构化条目里（与 TRANSIENT_RETRY 同一套写法），
    不新增列、不新增状态。**这里不落 HANDOFF_ALERTED**：标记由调用方在通知成功后
    调 `mark_alerted()` 写入，保证「通知失败 → 下一次还能再告警」。

    alert_at：端点路径传 2（第一次给引导、第二次升级）；流结束路径传 1
    （流已经结束，引导没有意义，直接升级）。
    """
    task_id = str((task or {}).get("id") or "")
    out = {"attempt": 0, "should_alert": False, "alerted": False}
    if not task_id:
        return out
    try:
        from src.domains.runtime.engine.transient_retry import (
            _append_task_error, parse_task_errors)
    except Exception as e:  # noqa: BLE001 - 计数失败不阻断自报流程
        log.warning(f"[handoff-guard] marker helpers unavailable task={task_id}: {e}")
        return out
    try:
        db, lock = _rt()
        with lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        attempt, alerted = 0, False
        for entry in parse_task_errors(row[0] if row else None):
            if not isinstance(entry, dict):
                continue
            if entry.get("error_code") == HANDOFF_MISSING_CODE:
                attempt = max(attempt, int(entry.get("attempt") or 0))
            elif entry.get("error_code") == HANDOFF_ALERTED_CODE:
                alerted = True
        attempt += 1
        _append_task_error(task_id, {
            "error_code": HANDOFF_MISSING_CODE, "attempt": attempt,
            "at": _now_iso(),
        })
        out["attempt"] = attempt
        out["alerted"] = alerted
        out["should_alert"] = (attempt >= int(alert_at or ESCALATE_AT)) and not alerted
        return out
    except Exception as e:  # noqa: BLE001 - 计数/落标记失败绝不影响自报与告警主流程
        log.warning(f"[handoff-guard] register missing handoff failed task={task_id}: {e}")
        return out


def mark_alerted(task: dict, attempt: int = 0) -> bool:
    """通知**成功之后**落 HANDOFF_ALERTED 标记（失败不落，下一次还能再告警）。"""
    task_id = str((task or {}).get("id") or "")
    if not task_id:
        return False
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error

        _append_task_error(task_id, {"error_code": HANDOFF_ALERTED_CODE,
                                     "attempt": int(attempt or 0)})
        return True
    except Exception as e:  # noqa: BLE001 - 标记失败只影响去重，不影响已送达事实
        log.warning(f"[handoff-guard] mark alerted failed task={task_id}: {e}")
        return False


def notify_missing_handoff(task: dict, report: dict) -> bool:
    """缺交接升级告警：给 Issue 归属人发固定文案（渠道无关，飞书只是其中一渠）。"""
    try:
        from src.domains.runtime.im.notify import notify_issue_event

        repo_key = str((task or {}).get("repo_key") or "")
        ident = _issue_ident((task or {}).get("issue_id"))
        if not repo_key or not ident:
            return False
        node = str((report or {}).get("node") or (task or {}).get("agent_type") or "")
        target = str((report or {}).get("target_agent") or "")
        text = (
            f"该任务已连续 {ESCALATE_AT} 次自报完成，但既没交下一棒、也没挂待审核/待澄清，"
            f"平台不会自动推进，请人工处理。\n"
            f"仓库：{_repo_full(repo_key)} / Issue：#{ident} / 节点：{node}"
            f"{('（下一棒 ' + target + '）') if target else ''}"
        )
        url = event_detail_url(task)
        notify_issue_event(repo_key, int(ident), "handoff_alert", text, event_url=url)
        log.warning(f"[handoff-guard] escalate alert sent repo={repo_key} issue=#{ident} "
                    f"node={node} task={task.get('id')} url={url or '-'}")
        return True
    except Exception as e:  # noqa: BLE001 - 告警失败不影响自报流程
        log.warning(f"[handoff-guard] escalate alert failed task={(task or {}).get('id')}: {e}")
        return False


def _repo_full(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import from_repo_key

        return from_repo_key(repo_key) or repo_key
    except Exception:
        return repo_key


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()