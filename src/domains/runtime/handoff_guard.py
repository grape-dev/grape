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
- **出口（满足任一即算交接完成）**：
  1. `a2a`：本任务源事件之后，同 issue 出现 `a2a_event` / `cross_scene_handoff`
     事件（排队态 `status=queued` 也是事件行，算已交）；
  2. `pending_review`：issue.status 已是 `pending_review`；
  3. `awaiting_input`：issue.status 已是 `awaiting_input`。

## 铁律（与「疑似提前结束」同一套做法：只做可见性）

- 只读判定，**不改任务终态、不改 issue 状态、不重放任何副作用**（评论/回帖/派发都不碰）；
- 任何判定失败（场景解析不到、节点不在流水线、库读异常、ident 非流水线单号）
  一律 fail-open 返回 `not_required`——宁可漏提示，不可对正常单喊话。
"""

from __future__ import annotations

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

        node = resolve_node(repo_key, scene_id, agent_type)
        if not node:
            report["reason"] = "node_unresolved"
            return report
        target_agent, skip_reason = _obligation_of(node)
        if not target_agent:
            report["reason"] = skip_reason
            return report
        report["target_agent"] = target_agent

        seq = int(event_seq if event_seq is not None
                  else (task.get("event_seq") or 0) or 0)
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