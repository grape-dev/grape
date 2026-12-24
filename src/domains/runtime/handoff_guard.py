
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

STATUS_NOT_REQUIRED = "not_required"
STATUS_OK = "ok"
STATUS_MISSING = "missing"

# 缺交接自报的「第二次」升级（写 agent_tasks.errors 结构化条目，不新增列/状态）
HANDOFF_MISSING_CODE = "HANDOFF_MISSING"
HANDOFF_ALERTED_CODE = "HANDOFF_ALERTED"
HANDOFF_RESUME_CODE = "HANDOFF_RESUME"
HANDOFF_RESUME_SKIPPED_CODE = "HANDOFF_RESUME_SKIPPED"
# Issue #7026：续跑轮成功交棒后的终态自愈标记（写入时取代 SKIPPED，指标据此排除）。
HANDOFF_RECOVERED_CODE = "HANDOFF_RECOVERED"
# transient_retry 裁剪窗口必须保活的交接条目码（errors 只留 5 槽，计数/标记
# 被挤出 = 续跑闸门失效；_pin_codes 经此单一事实源取值）。
HANDOFF_CARRY_CODES = frozenset({
    HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE,
    HANDOFF_RESUME_CODE, HANDOFF_RESUME_SKIPPED_CODE,
    HANDOFF_RECOVERED_CODE,
})
ESCALATE_AT = 2

RESUME_SKIP_REASONS = (
    "engine_no_resume",
    "no_session",
    "session_busy",
    "status_not_active",
    "requeue_failed",
)


def _rt():
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def _issue_ident(issue_id: Any) -> str:
    ident = normalize_issue_ident(issue_id)
    if not ident or not is_actionable_issue_number(ident):
        return ""
    return ident


# issue.status 里的内部终态（已关闭 Issue 的权威平台侧 state 另见 `_platform_issue_state`）
_TERMINAL_STATUSES = ("completed", "cancelled", "failed", "closed")


def _platform_issue_state(repo_key: str, ident: str) -> str:
    try:
        from src.domains.runtime.issues_center import _issue_repo_state_closed

        return "closed" if _issue_repo_state_closed(repo_key, ident) else "open"
    except Exception as e:  # noqa: BLE001 - 平台态读失败不阻断交接判定
        log.warning(f"[handoff-guard] platform state read failed "
                    f"repo={repo_key} issue={ident}: {e}")
        return ""


def _read_issue(repo_key: str, ident: str):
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
    _status = (row[1] or "").strip()
    if _status in _TERMINAL_STATUSES or _status in _WAITING_STATUSES:
        return (row[0], row[1], row[2], row[3], "")
    return (row[0], row[1], row[2], row[3], _platform_issue_state(repo_key, ident))


def resolve_node(repo_key: str, scene_id: str, agent_type: str) -> dict:
    try:
        from src.domains.mgmt.public import get_pipeline_config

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
    handoff = (node.get("handoff") or "").strip().lower()
    nxt = (node.get("next") or "").strip()
    if handoff != "a2a":
        # 末节点（complete）/ 历史场景未配 handoff：不要求交接
        return "", f"node_handoff_{handoff or 'none'}"
    if nxt in ("", "done"):
        return "", "node_terminal"
    return nxt, ""


def _waits_for_dispatch(node: dict) -> bool:
    try:
        from src.domains.mgmt.public import node_waits_for_dispatch as _impl
        return _impl(node or {}, {})
    except Exception:  # noqa: BLE001 - 解析失败按无豁免处理（保持既有判定）
        return False


def _handoff_event_exists(repo_key: str, ident: str, event_seq: int) -> bool:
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


def _event_payload(repo_key: str, event_seq: int) -> dict:
    """读取事件 payload（dict）；读取失败/无行返回空 dict。"""
    if event_seq <= 0:
        return {}
    try:
        db, lock = _rt()
        with lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE repo_key=? AND seq=?",
                      (repo_key, int(event_seq)))
            row = c.fetchone()
        raw = row[0] if row else None
        if not raw:
            return {}
        payload = json.loads(raw) if isinstance(raw, str) else raw
        return payload if isinstance(payload, dict) else {}
    except Exception as e:  # noqa: BLE001 - 读不到按无基线标记处理（保持既有判定）
        log.warning(f"[handoff-guard] event payload read failed "
                    f"repo={repo_key} seq={event_seq}: {e}")
        return {}


def _scene_recommend_event(repo_key: str, event_seq: int) -> bool:
    """事件 payload 是否带 ``scene_recommend`` 标记（读路径复用 ``_event_payload``）。"""
    return bool(_event_payload(repo_key, event_seq).get("scene_recommend"))


def _parse_dt_safe(value):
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


def _commands(repo_key: str, ident: str) -> list[str]:
    """三条出口的可执行命令模板（环境变量为 agent 工位已注入的约定变量）。

    下一棒由 agent 判断：a2a 目标只留占位符，平台不注入场景 `next` 节点名。
    """
    try:
        from src.kernel.repo_key import from_repo_key

        repo_full = from_repo_key(repo_key) or ""
    except Exception as e:  # noqa: BLE001 - 只用于拼提示命令，取不到就留空
        log.debug(f"[handoff-guard] repo_full failed repo={repo_key}: {e}")
        repo_full = ""
    a2a = (  # noqa: UP031 - shell 命令模板，%s 是给 agent 的占位符
        'grape a2a handoff --json \'{"agent":"<你判断的下一站>","payload":'
        '{"repository":"%s","account":"${ACCOUNT:-$BOT_USERNAME}",'
        '"issue_number":%s,"context":"<本次结论一句话>"}}\' --json-out'
    ) % (repo_full, ident)
    pending = (
        'grape issues pending-review --issue_id "$GRAPE_ISSUE_ID" '
        '--json \'{"review_points":"<需要人决定的点：是否继续、是否结束>"}\''
    )
    awaiting = (
        'grape issues awaiting-input --issue_id "$GRAPE_ISSUE_ID" '
        '--json \'{"questions":"<需要用户回答的问题>"}\''
    )
    return [a2a, pending, awaiting]


def _guidance(node_id: str) -> str:
    """缺交接的续跑指引：下一棒交给谁由 agent 判断，出口之一是把决定权交给人。"""
    return (
        f"[交接校验] 本任务（节点 {node_id or '-'}）已经收尾，但没有检测到任何交接动作。"
        "下一棒不会自己启动，直接结束 = 这条链停在这里。\n"
        "下一棒交给谁由你判断，平台不替你指定；确实没有后续动作时，就交给人来收尾。\n"
        "结束前必须完成下面三选一：\n"
        "  1) 交下一棒（推荐）：调用 grape a2a handoff，agent 填你判断的下一站；\n"
        "     若返回 skipped（下游在跑/门禁拦截），不要重试，直接做 2)。\n"
        "  2) 挂待审核：grape issues pending-review，把后续决定交给人——\n"
        "     是否继续推进、是否结束本单，都由负责人定，写清需要人确认什么；\n"
        "  3) 挂待澄清：grape issues awaiting-input，写清需要用户回答什么才能继续。\n"
        "现在不要结束本次会话，先执行上面其中一条命令。"
    )


def check_task_handoff(task: dict, *, event_seq: int | None = None) -> dict:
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
            report["reason"] = "no_issue_binding"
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
            report["reason"] = "scene_recommend_platform_handoff"
            return report

        # Issue #7290：派发卡片基线不可解析时该事件已被派发闸门阻断，不能按
        # 「缺交接」追责 agent（同 node_unresolved 的 fail-open 拒绝分支）。
        from src.kernel.sha_snapshot import SNAPSHOT_FIELD, SNAPSHOT_UNRESOLVED_FIELD
        _evt_payload = _event_payload(repo_key, seq)
        if (_evt_payload.get(SNAPSHOT_UNRESOLVED_FIELD)
                and not str(_evt_payload.get(SNAPSHOT_FIELD) or "").strip()):
            report["reason"] = "target_base_sha_unresolved"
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
        report["commands"] = _commands(repo_key, ident)
        report["guidance"] = _guidance(agent_type)
        return report
    except Exception as e:  # noqa: BLE001 - fail-open：判定异常绝不阻断自报完成
        log.warning(f"[handoff-guard] check failed task={task.get('id')}: {e}")
        report["status"] = STATUS_NOT_REQUIRED
        report["reason"] = "error"
        return report


def guard_context_from_task(task: dict) -> dict:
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
    try:
        from src.domains.mgmt.public import meta_value

        base = str(meta_value("web_base_url") or "").strip().rstrip("/")
        return base if _is_public_base(base) else ""
    except Exception:  # noqa: BLE001 - 配置读失败只影响链接
        return ""


def _is_public_base(base: str) -> bool:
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
    try:
        from src.domains.runtime.engine.node_artifacts import client_version_ok

        return bool(client_version_ok(str(client_version or "")))
    except Exception as e:  # noqa: BLE001 - 版本门不可判定按旧客户端处理
        log.debug(f"[handoff-guard] gate version check skipped: {e}")
        return False


def register_missing_handoff(task: dict, alert_at: int = ESCALATE_AT) -> dict:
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


def mark_handoff_recovered(task: dict) -> bool:
    """Issue #7026：曾缺交接的任务终态自愈标记（只在 complete_task 收口点调用）。

    仅当 errors 已带 HANDOFF_MISSING/HANDOFF_ALERTED（先做零成本预过滤，正常任务
    不进判定）且 ``check_task_handoff`` 返回 ok 时写入 HANDOFF_RECOVERED；原始
    MISSING/ALERTED 条目保留不删。not_required（含 fail-open 的 reason=error 与
    node_unresolved/issue_closed）不是交棒证据，一律不判自愈。写入时取代
    HANDOFF_RESUME_SKIPPED（续跑被跳过的过程结论被终态事实取代），pinned 条目
    不超 5 槽预算。标记失败只影响可见性，绝不阻断收尾。
    """
    task_id = str((task or {}).get("id") or "")
    if not task_id:
        return False
    try:
        from src.domains.runtime.engine.transient_retry import parse_task_errors

        db, lock = _rt()
        with lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = [e for e in parse_task_errors(row[0] if row else None)
                   if isinstance(e, dict)]
        codes = {e.get("error_code") for e in entries}
        if HANDOFF_RECOVERED_CODE in codes:
            return True
        if not ({HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE} & codes):
            return False
        report = check_task_handoff(task)
        if report.get("status") != STATUS_OK:
            return False
        last_attempt = 0
        for e in entries:
            if e.get("error_code") == HANDOFF_MISSING_CODE:
                try:
                    last_attempt = max(last_attempt, int(e.get("attempt") or 0))
                except (TypeError, ValueError):
                    pass
        _store_resume_entry(task_id, {
            "error_code": HANDOFF_RECOVERED_CODE,
            "from": report.get("reason") or "",
            "attempt": last_attempt,
            "at": _now_iso(),
        }, drop_codes=frozenset({HANDOFF_RESUME_SKIPPED_CODE}))
        log.info(f"[handoff-guard] handoff recovered task={task_id} "
                 f"from={report.get('reason')} attempt={last_attempt}")
        return True
    except Exception as e:  # noqa: BLE001 - 恢复标记失败绝不阻断收尾
        log.warning(f"[handoff-guard] mark recovered failed task={task_id}: {e}")
        return False


def notify_missing_handoff(task: dict, report: dict) -> bool:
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
    entries = _error_entries(row_errors if row_errors is not None
                             else (task or {}).get("errors"))
    return any(isinstance(e, dict) and e.get("error_code") == HANDOFF_RESUME_CODE
               for e in entries)


def _resume_reason(engine_name: str, row: dict) -> tuple[str, str]:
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
            # Issue #6720：判定与回队之间存在竞态——交棒事件可能在 check 之后才落库，
            # 此时回队会把已 handoff 成功的任务打回重跑。锁内再核一次，已 ok 直接短路。
            _recheck = check_task_handoff(task)
            if str(_recheck.get("status") or "") == STATUS_OK:
                log.info(f"[handoff-guard] resume skipped task={task_id}: handoff ok "
                         f"(reason={_recheck.get('reason') or 'ok'})")
                return {"started": False, "reason": "handoff_ok"}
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


def _store_resume_entry(task_id: str, entry: dict, drop_codes=frozenset()):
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
        entries = [e for e in entries
                   if e.get("error_code") != code
                   and e.get("error_code") not in drop_codes]
        entries.append(entry)
        # 保留最近 N-2 条 + 交接保活条目（计数条目丢失 = 续跑闸门失效）；
        # keep_codes 与 transient_retry._pin_codes 同取 HANDOFF_CARRY_CODES 单一事实源
        keep_codes = HANDOFF_CARRY_CODES
        pinned = [e for e in entries if e.get("error_code") in keep_codes]
        rest = [e for e in entries if e.get("error_code") not in keep_codes]
        budget = max(0, TASK_ERROR_SLOTS - len(pinned))
        final = (rest[-budget:] if budget else []) + pinned
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(final, ensure_ascii=False), task_id))
        db.commit()


def _append_resume_marker(task: dict, source: str) -> None:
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
    try:
        holder = svc._session_serial_holder(db.cursor(), task_id)
    except Exception:
        return False
    return not holder


def _mark_resume_skipped(task_id: str, reason: str) -> None:
    try:
        _store_resume_entry(task_id, {
            "error_code": HANDOFF_RESUME_SKIPPED_CODE, "reason": reason, "at": _now_iso(),
        })
    except Exception as e:  # noqa: BLE001 - 标记失败只影响可见性
        log.debug(f"[handoff-guard] mark resume skipped failed task={task_id}: {e}")


def _digest12(text: str) -> str:
    if not text:
        return ""
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def resume_pending(task: dict) -> bool:
    if (task or {}).get("status") in ("completed", "failed", "cancelled",
                                      "timeout_failed", "blocked", "running"):
        return False
    return _has_resume_marker(task)


def _alert_fields(task: dict, report: dict, attempt: int) -> list[tuple[str, str]]:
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

