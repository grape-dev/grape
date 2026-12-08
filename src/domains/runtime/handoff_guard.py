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
- **已关闭 Issue 不要求交接**：平台侧 `state=closed`（含 duplicate 归并关闭）视为
  终态，直接 `not_required`。内部 `issue.status` 可能仍滞留 `processing`，不能只
  看内部状态，否则每次归并收尾都会误报缺失/告警。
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
告警标记在**通知成功之后**才落库（失败可重试）。平台不代 agent 决定下一棒：
缺交接只做「续跑一次，把交棒出口回灌会话」，不可续跑才升级告警，由人或 agent 自己推进。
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
HANDOFF_RESUME_CODE = "HANDOFF_RESUME"
HANDOFF_RESUME_SKIPPED_CODE = "HANDOFF_RESUME_SKIPPED"
# transient_retry 裁剪窗口必须保活的交接条目码（errors 只留 5 槽，计数/标记
# 被挤出 = 续跑闸门失效；_pin_codes 经此单一事实源取值）。
HANDOFF_CARRY_CODES = frozenset({
    HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE,
    HANDOFF_RESUME_CODE, HANDOFF_RESUME_SKIPPED_CODE,
})
ESCALATE_AT = 2

# 续跑跳过的结构化原因（写入 HANDOFF_RESUME_SKIPPED.reason，测试按枚举断言）
RESUME_SKIP_REASONS = (
    "engine_no_resume",     # 引擎不具备会话续跑能力
    "no_session",           # 任务行没有任何可用会话指针
    "session_busy",         # 同会话仍有 running/dispatched 兄弟
    "status_not_active",    # 任务不在 running/dispatched
    "requeue_failed",       # 回队失败（代次/状态竞态）
)

# transient_retry 裁剪窗口必须保活的交接条目码（errors 只留 5 槽，计数/标记
# 被挤出 = 续跑闸门失效；_pin_codes 经此单一事实源取值）。
HANDOFF_CARRY_CODES = frozenset({
    HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE,
    HANDOFF_RESUME_CODE, HANDOFF_RESUME_SKIPPED_CODE,
})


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


# issue.status 里的内部终态（已关闭 Issue 的权威平台侧 state 另见 `_platform_issue_state`）
_TERMINAL_STATUSES = ("completed", "cancelled", "failed", "closed")


def _platform_issue_state(repo_key: str, ident: str) -> str:
    """平台侧 Issue 原生 state（open/closed，VCS 权威只读）；失败按未关闭处理。

    duplicate 归并等场景会关闭 VCS 侧 Issue，但内部 `issue.status` 可能仍是
    `processing`（历史存量数据），只看内部状态会把已终结的 Issue 误判为缺失交接。
    VCS/无 token 读失败时 `_issue_repo_state_closed` 返回 False（fail-open），这里
    归一为 `open`——未知不升级为终态，不把在途单误判为已关闭。
    """
    try:
        from src.domains.runtime.issues_center import _issue_repo_state_closed

        return "closed" if _issue_repo_state_closed(repo_key, ident) else "open"
    except Exception as e:  # noqa: BLE001 - 平台态读失败不阻断交接判定
        log.warning(f"[handoff-guard] platform state read failed "
                    f"repo={repo_key} issue={ident}: {e}")
        return ""


def _read_issue(repo_key: str, ident: str):
    """读 issue 行（id/status/scene_id/issue_number/platform_state）；读不到返回 None。

    平台侧 state 随同一次读取带回，供终态短路判定（`state=closed` → not_required）。
    返回 5 元组；兼容历史 4 元组（缺省 state 按空串处理）。
    """
    db, lock = _rt()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, scene_id, issue_number FROM issue "
            "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, ident),
        )
        row = c.fetchone()
    if not row:
        return None
    # 内部终态/暂停态已能独立短路，无需再打一次 VCS 读平台态（避免每单固定往返）。
    _status = (row[1] or "").strip()
    if _status in _TERMINAL_STATUSES or _status in _WAITING_STATUSES:
        return (row[0], row[1], row[2], row[3], "")
    return (row[0], row[1], row[2], row[3], _platform_issue_state(repo_key, ident))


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


def _waits_for_dispatch(node: dict) -> bool:
    """本节点是否必须等组织下派批次终态后再推进。

    组织下派节点、org-dispatch-cli 技能、下一节点是组织聚合，或节点显式声明
    ``wait_for_dispatch=true``。这类节点的推进权在批次终态钩子，不在 agent；
    判成缺交接会误发告警并把正常聚合链续跑一遍。
    `node` 由 `resolve_node` 一次解析给出，这里不再二次取流水线配置。
    """
    try:
        from src.domains.mgmt.public import node_waits_for_dispatch as _impl
        return _impl(node or {}, {})
    except Exception:  # noqa: BLE001 - 解析失败按无豁免处理（保持既有判定）
        return False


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
    """容错时间解析（ISO/空格分隔/带时区）——只在无 event_seq 的兜底路径用。

    naive（无时区）值按**存储层口径**补时区（MySQL=CST 墙钟 / SQLite=UTC，与
    kernel.time_utils.normalize_event_time 同源）；带时区值零变化。混合口径下
    （事件表墙钟 × 任务行 UTC ISO）把 naive 当 UTC 会产生 ±tz 偏移：任务自己的
    派发事件被误判为「开始后的交接」→ guard 永久误 ok（#5425 全量模拟实测 +8h；
    与 Issue #1487 同根因）。
    """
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
        # naive 按存储层口径补时区（MySQL=CST / SQLite=UTC）；口径工具异常回退旧
        # 口径（naive=UTC），保持兜底路径 fail-open。
        try:
            from src.kernel.time_utils import normalize_event_time as _norm
            _aware = datetime.fromisoformat(str(_norm(raw)))
            if _aware.tzinfo is not None:
                return _aware
        except Exception as e:  # noqa: BLE001 - 口径工具失败回退保守解析
            log.debug(f"[handoff-guard] storage-tz normalize failed ({raw!r}): {e}")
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
        # 平台侧 state（closed/duplicate 归并关闭）与内部终态等价短路：已终结的
        # Issue 不存在应交接的后续，不再进入缺失/告警流程（终态短路优先于场景解析）。
        platform_state = str(row[4] if len(row) > 4 else "").strip().lower()
        if status in _TERMINAL_STATUSES:
            report["reason"] = f"issue_terminal:{status}"
            return report
        if platform_state == "closed":
            report["reason"] = "issue_closed"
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

        # 组织下派 / 声明 wait_for_dispatch 的节点：下一棒由批次终态驱动，
        # 不是 agent 该交的棒。判为无义务，避免流收尾被误判缺交接后告警。
        if _waits_for_dispatch(node):
            report["reason"] = "wait_for_dispatch"
            return report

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
        try:
            _att = int((report or {}).get("attempt") or 0)
        except (TypeError, ValueError):
            _att = 0
        _lead = (f"该任务已连续 {_att} 次自报完成" if _att > 1
                 else "该任务自报完成")
        text = (
            f"{_lead}，但既没交下一棒、也没挂待审核/待澄清，"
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

# ══════════════════════════════════════════════════════════════════════════
# 缺交接续跑（R1，Issue #5425）——00948cd41 重构误删块，按 dc1179c6d 契约恢复。
# service.py 三处调用（complete_task 守卫 / finalize_by_stream_end 守卫 + 首次
# 续跑）从未删除；函数缺失期间 import 异常被收尾路径的宽 except 静默吞掉，
# 「迟到收尾保护」与「首跑续跑」双双断链（PR #2871 双轨第 23 轮 Critical）。
# ══════════════════════════════════════════════════════════════════════════

def _task_row(task_id: str) -> dict:
    db, _lock = _rt()
    row = db.cursor().execute(
        "SELECT id, status, runtime_id, runtime_session_id, issue_session_id, "
        "errors, started_at, agent_type, repo_key FROM agent_tasks WHERE id=?",
        (task_id,)).fetchone()
    if not row:
        return {}
    cols = ("id", "status", "runtime_id", "runtime_session_id", "issue_session_id",
            "errors", "started_at", "agent_type", "repo_key")
    return dict(zip(cols, row))


def _error_entries(raw) -> list:
    try:
        from src.domains.runtime.engine.transient_retry import parse_task_errors

        return parse_task_errors(raw)
    except Exception:  # noqa: BLE001 - 标记解析失败按无标记处理
        return []


def _has_resume_marker(task: dict, row_errors=None) -> bool:
    """任务是否已发起过续跑（只看结构化条目，不看业务原因文本）。"""
    entries = _error_entries(row_errors if row_errors is not None
                             else (task or {}).get("errors"))
    return any(isinstance(e, dict) and e.get("error_code") == HANDOFF_RESUME_CODE
               for e in entries)


def _resume_reason(engine_name: str, row: dict) -> tuple[str, str]:
    """(resume_ok, skip_reason)：引擎能力 + 会话指针前置判定。"""
    if (row.get("status") or "") not in ("running", "dispatched"):
        return "", "status_not_active"
    if not (row.get("runtime_session_id") or row.get("issue_session_id")):
        return "", "no_session"
    if engine_name:
        try:
            from src.domains.runtime.engine.descriptor import supports_session_resume

            if not supports_session_resume(engine_name):
                return "", "engine_no_resume"
        except Exception:  # noqa: BLE001 - descriptor 不可用按不支持处理
            return "", "engine_no_resume"
    return "ok", ""


def _engine_name(runtime_id) -> str:
    if not runtime_id:
        return ""
    try:
        from src.domains.runtime.engine.instances import runtime_instance_name

        return runtime_instance_name(runtime_id) or ""
    except Exception:  # noqa: BLE001 - 反查失败由 _resume_reason 兜底
        return ""


def _issue_session_pointer(task: dict, row: dict) -> str:
    """回填该 Issue 会话当前 runtime_session_id（沿用引擎守卫口径）。

    优先读 issue_agent_session（最新产出者权威），缺失时返回任务行原值。
    引擎名不一致时不回填（跨引擎续接会假成功 → 引擎开新会话）。
    """
    isid = row.get("issue_session_id") or ""
    if not isid:
        return row.get("runtime_session_id") or ""
    try:
        from src.api.session_store import get_issue_session
        from src.domains.runtime.engine.instances import canonical_engine

        repo_key = (task or {}).get("repo_key") or ""
        agent_type = (task or {}).get("agent_type") or ""
        ident = _issue_ident((task or {}).get("issue_id"))
        if not (repo_key and agent_type and ident):
            return row.get("runtime_session_id") or ""
        isess = get_issue_session(repo_key, agent_type, f"#{ident}")
        if not isess:
            return row.get("runtime_session_id") or ""
        sid = isess.get("runtime_session_id") or ""
        if not sid:
            return row.get("runtime_session_id") or ""
        ptr_engine = isess.get("session_engine") or ""
        engine_name = _engine_name(row.get("runtime_id"))
        if ptr_engine and engine_name and (
                canonical_engine(ptr_engine) != canonical_engine(engine_name)):
            return row.get("runtime_session_id") or ""
        return sid
    except Exception as e:  # noqa: BLE001 - 指针回填失败退回原指针，不阻断续跑
        log.debug(f"[handoff-guard] issue session pointer read failed: {e}")
        return row.get("runtime_session_id") or ""


def resume_missing_handoff(task: dict, report: dict, *, source: str = "complete") -> dict:
    """首次缺交接 → 用原会话重派原任务续跑一次（R1，Issue #5425）。

    前置（任一不满足 → {started:false, reason}，不重试、不抛错）：
      1. attempt == 1（每任务只续跑一次；attempt≥2 直接升级）；
      2. errors 无 HANDOFF_RESUME（跨进程防重：回队后旧流又走到这里也不二次续跑）；
      3. 任务 status ∈ running/dispatched；
      4. 引擎具备会话续跑能力（descriptor 单源 supports_session_resume）；
      5. 任务行有 runtime_session_id 或 issue_session_id。

    并发守卫：db_lock 内用 _session_serial_holder 确认同会话无 running/dispatched
    兄弟后，再以 started_at 代次乐观条件 requeue_task(force=True, resume_prompt=…,
    resume_session_id=…)。回队与续跑载荷（prompt=guidance、会话指针、
    stream_ended/self_reported 复位）在**同一条 UPDATE** 落库——分成两次提交会让
    另一进程 worker 在窗口内认领并读到旧 prompt，续跑退化成原任务重跑。
    成功 → {started:true}；失败 → {started:false, reason}（枚举见 RESUME_SKIP_REASONS）。

    只改 agent_tasks（status/prompt/started_at/stream_ended/self_reported/errors），
    不改 issue 状态、不派发新任务行、不新增列。
    """
    task_id = str((task or {}).get("id") or "")
    if not task_id:
        return {"started": False, "reason": "status_not_active"}
    try:
        attempt = int((report or {}).get("attempt") or 0)
        guidance = str((report or {}).get("guidance") or "")
        row = _task_row(task_id)
        if not row:
            return {"started": False, "reason": "status_not_active"}
        if _has_resume_marker(task, row.get("errors")):
            # 已发起过续跑（跨进程幂等）：不重复、不再写 SKIPPED（不是环境失败）。
            return {"started": False, "reason": "status_not_active"}
        if attempt != 1:
            return {"started": False, "reason": "status_not_active"}
        if not guidance:
            return {"started": False, "reason": "no_session"}
        engine_name = _engine_name(row.get("runtime_id"))
        _ok, skip = _resume_reason(engine_name, row)
        if skip:
            _mark_resume_skipped(task_id, skip)
            log.info(f"[handoff-guard] resume skipped task={task_id} reason={skip} "
                     f"engine={engine_name or '-'}")
            return {"started": False, "reason": skip}

        from src.domains.runtime.engine import service as svc

        pointer = _issue_session_pointer(task, row)
        started_at = row.get("started_at") or ""
        # 锁口径与 claim/requeue 一致：进程级 db_lock（RLock，requeue_task 内可重入）。
        # 不用域 owner 锁——它与 db_lock 不是同一把，交错获取会与写路径死锁。
        from src.kernel.session_manager import db_lock as _db_lock

        db, _domain_lock = _rt()
        with _db_lock:
            if not _session_free(svc, task_id, db):
                _mark_resume_skipped(task_id, "session_busy")
                return {"started": False, "reason": "session_busy"}
            requeued = svc.requeue_task(
                task_id, force=True, expect_started_at=started_at or None,
                resume_prompt=guidance, resume_session_id=pointer or None)
            if not requeued:
                _mark_resume_skipped(task_id, "requeue_failed")
                log.info(f"[handoff-guard] resume requeue failed task={task_id}")
                return {"started": False, "reason": "requeue_failed"}
        _append_resume_marker(task, source)
        log.warning(f"[handoff-guard] resume scheduled task={task_id} source={source} "
                    f"engine={engine_name or '-'} pointer={bool(pointer)}")
        return {"started": True}
    except Exception as e:  # noqa: BLE001 - 续跑编排失败 → 升级告警兜底
        log.warning(f"[handoff-guard] resume failed task={task_id}: {e}")
        _mark_resume_skipped(task_id, "requeue_failed")
        return {"started": False, "reason": "requeue_failed"}


def _store_resume_entry(task_id: str, entry: dict):
    """把续跑相关条目合并进 agent_tasks.errors（保活 HANDOFF_MISSING，防无限续跑）。

    为什么不能直接用 _append_task_error：#5425 的续跑在 attempt=1 之后追加
    HANDOFF_RESUME；而 transient_retry 的 errors 只保留最近 5 条，续跑轮再命中
    HANDOFF_RESUME_SKIPPED / RECENT_FORCE_REQUEUE / 业务错误后，**HANDOFF_MISSING
    计数条目会被挤出窗口** → 续跑轮再自报时 attempt 重新从 1 开始 → 每轮都续跑，
    形成无限续跑（且每次都会回队打断正在跑的会话）。

    这里按 error_code 原地合并（同类只保留最后一条），并把 HANDOFF_MISSING /
    HANDOFF_ALERTED 始终保留在裁剪窗口内。只复用既有 errors 列，不新增列。
    调用方已持有 db_lock 时（requeue 同事务路径）可传入 cursor。
    """
    code = (entry or {}).get("error_code") or ""
    if not task_id or not code:
        return
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, parse_task_errors)

    db, lock = _rt()
    with lock:
        c = db.cursor()
        row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = [e for e in parse_task_errors(row[0] if row else None)
                   if isinstance(e, dict)]
        entries = [e for e in entries if e.get("error_code") != code]
        entries.append(entry)
        # 保留最近 N-2 条 + 交接计数两条（计数条目丢失 = 续跑闸门失效）
        keep_codes = {HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE}
        pinned = [e for e in entries if e.get("error_code") in keep_codes]
        rest = [e for e in entries if e.get("error_code") not in keep_codes]
        budget = max(0, TASK_ERROR_SLOTS - len(pinned))
        final = (rest[-budget:] if budget else []) + pinned
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(final, ensure_ascii=False), task_id))
        db.commit()


def _append_resume_marker(task: dict, source: str) -> None:
    """落 HANDOFF_RESUME{attempt:1, source, at}；原 prompt 只记长度 + hash 摘要。"""
    task_id = str((task or {}).get("id") or "")
    if not task_id:
        return
    try:
        orig = str((task or {}).get("prompt") or "")
        _store_resume_entry(task_id, {
            "error_code": HANDOFF_RESUME_CODE, "attempt": 1, "source": source,
            "at": _now_iso(), "prompt_chars": len(orig),
            "prompt_sha256_12": _digest12(orig),
        })
    except Exception as e:  # noqa: BLE001 - 标记失败只影响可见性/防重，回队已生效
        log.warning(f"[handoff-guard] append resume marker failed task={task_id}: {e}")


def _session_free(svc, task_id: str, db) -> bool:
    """同会话并发守卫：db_lock 内无 running/dispatched 兄弟（查询异常 → 不续跑）。"""
    try:
        holder = svc._session_serial_holder(db.cursor(), task_id)
    except Exception:
        return False
    return not holder


def _mark_resume_skipped(task_id: str, reason: str) -> None:
    """落 HANDOFF_RESUME_SKIPPED{reason}（幂等：同任务同原因只保留最后一条）。"""
    try:
        _store_resume_entry(task_id, {
            "error_code": HANDOFF_RESUME_SKIPPED_CODE, "reason": reason, "at": _now_iso(),
        })
    except Exception as e:  # noqa: BLE001 - 标记失败只影响可见性
        log.debug(f"[handoff-guard] mark resume skipped failed task={task_id}: {e}")


def _digest12(text: str) -> str:
    """原文摘要（续跑条目只记长度 + hash 前 12 位，不存第二份 prompt）。"""
    if not text:
        return ""
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def resume_pending(task: dict) -> bool:
    """任务是否「已发起续跑、续跑轮尚未收尾」（stale 客户端收尾保护用）。

    判据：errors 有 HANDOFF_RESUME 且 status 非 running 且非终态
    （回队后排 queued/dispatched 等待续跑轮）。续跑轮已被认领（running）= 新执行
    在跑，必须允许它自己定案；终态任务一律不算 pending。
    """
    if (task or {}).get("status") in ("completed", "failed", "cancelled",
                                      "timeout_failed", "blocked", "running"):
        return False
    return _has_resume_marker(task)


def _alert_fields(task: dict, report: dict, attempt: int) -> list[tuple[str, str]]:
    """升级告警的结构化字段（仓库/Issue/节点/下一棒/连续次数/建议下一步）。"""
    repo_key = str((task or {}).get("repo_key") or "")
    ident = _issue_ident((task or {}).get("issue_id"))
    node = str((report or {}).get("node") or (task or {}).get("agent_type") or "")
    target = str((report or {}).get("target_agent") or "")
    fields = [
        ("📦 仓库", _repo_full(repo_key) or "—"),
        ("🎯 Issue", f"#{ident}" if ident else "—"),
        ("🧩 节点", node or "—"),
        ("➡️ 下一棒", target or "无（需人工决定下一步）"),
        ("🔁 连续自报", f"{int(attempt or ESCALATE_AT)} 次"),
        ("🧭 建议下一步", f"核对节点产物后手工交接给 {target}" if target
         else "核对节点产物后手工挂待审核/待澄清"),
    ]
    return fields


def _alert_text(task: dict, report: dict, attempt: int) -> str:
    """升级告警正文（纯文本渠道 fallback 的唯一来源，卡片正文同源）。"""
    repo_key = str((task or {}).get("repo_key") or "")
    ident = _issue_ident((task or {}).get("issue_id"))
    node = str((report or {}).get("node") or (task or {}).get("agent_type") or "")
    target = str((report or {}).get("target_agent") or "")
    lines = [
        f"该任务已连续 {int(attempt or ESCALATE_AT)} 次自报完成，但既没交下一棒、"
        f"也没挂待审核/待澄清，平台不会自动推进，请人工处理。",
        f"仓库：{_repo_full(repo_key)} / Issue：#{ident} / 节点：{node}"
        f"{('（下一棒 ' + target + '）') if target else ''}",
        f"建议下一步：{'核对节点产物后手工交接给 ' + target if target else '核对节点产物后手工挂待审核/待澄清'}",
    ]
    url = event_detail_url(task)
    if url:
        lines.append(f"事件详情：{url}")
    return "\n".join(lines)

