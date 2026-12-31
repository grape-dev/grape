
from __future__ import annotations

import json
import os
import re
from typing import Any

from src.kernel.config import log
from src.kernel.issue_ident import (
    is_actionable_issue_number,
    normalize_issue_ident,
)

HANDOFF_EXIT_A2A = "a2a"
HANDOFF_EXIT_PENDING_REVIEW = "pending_review"
HANDOFF_EXIT_AWAITING_INPUT = "awaiting_input"
HANDOFF_EXITS = (
    HANDOFF_EXIT_A2A,
    HANDOFF_EXIT_PENDING_REVIEW,
    HANDOFF_EXIT_AWAITING_INPUT,
)

_HANDOFF_EVENT_TYPES = ("a2a_event", "cross_scene_handoff")

_DEDUP_REUSE_REASON_PREFIXES = (
    "duplicate_key", "duplicate_fingerprint", "duplicate_a2a",
    "cross_channel_active",
)
_REUSED_EVENT_INVALID_STATUSES = ("failed", "cancelled")

_WAITING_STATUSES = (HANDOFF_EXIT_PENDING_REVIEW, HANDOFF_EXIT_AWAITING_INPUT)

STATUS_NOT_REQUIRED = "not_required"
STATUS_OK = "ok"
STATUS_MISSING = "missing"

HANDOFF_MISSING_CODE = "HANDOFF_MISSING"
HANDOFF_ALERTED_CODE = "HANDOFF_ALERTED"
HANDOFF_RESUME_CODE = "HANDOFF_RESUME"
HANDOFF_RESUME_SKIPPED_CODE = "HANDOFF_RESUME_SKIPPED"
HANDOFF_RECOVERED_CODE = "HANDOFF_RECOVERED"
# Issue #7760：等待后台命令等中间态流结束的续跑标记（与缺交接续跑分离，
# 不计入交接校验次数；后续真正完成仍可走一次缺交接续跑）。
INTERMEDIATE_RESUME_CODE = "STREAM_INTERMEDIATE_RESUME"
# transient_retry 裁剪窗口必须保活的交接条目码（errors 只留 5 槽，计数/标记
# 被挤出 = 续跑闸门失效；_pin_codes 经此单一事实源取值）。
HANDOFF_CARRY_CODES = frozenset({
    HANDOFF_MISSING_CODE, HANDOFF_ALERTED_CODE,
    HANDOFF_RESUME_CODE, HANDOFF_RESUME_SKIPPED_CODE,
    HANDOFF_RECOVERED_CODE,
    INTERMEDIATE_RESUME_CODE,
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


_TERMINAL_STATUSES = ("completed", "cancelled", "failed", "closed")


def _platform_issue_state(repo_key: str, ident: str) -> str:
    try:
        from src.domains.runtime.issues_center import _issue_repo_state_closed

        return "closed" if _issue_repo_state_closed(repo_key, ident) else "open"
    except Exception as e:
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
    except Exception as e:
        log.warning(f"[handoff-guard] resolve node failed repo={repo_key} "
                    f"scene={scene_id} agent={agent_type}: {e}")
    return {}


def _obligation_of(node: dict) -> tuple[str, str]:
    handoff = (node.get("handoff") or "").strip().lower()
    nxt = (node.get("next") or "").strip()
    if handoff != "a2a":
        return "", f"node_handoff_{handoff or 'none'}"
    if nxt in ("", "done"):
        return "", "node_terminal"
    return nxt, ""


def _waits_for_dispatch(node: dict) -> bool:
    try:
        from src.domains.mgmt.public import node_waits_for_dispatch as _impl
        return _impl(node or {}, {})
    except Exception:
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
    except Exception as e:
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
        try:
            from src.kernel.time_utils import normalize_event_time as _norm
            _aware = datetime.fromisoformat(str(_norm(raw)))
            if _aware.tzinfo is not None:
                return _aware
        except Exception as e:
            log.debug(f"[handoff-guard] storage-tz normalize failed ({raw!r}): {e}")
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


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


def _reused_handoff_event_valid(repo_key: str, ident: str, target_agent: str,
                               event_seq: int) -> bool:
    if event_seq <= 0:
        return False
    db, lock = _rt()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT issue_id, event_type, agent_type, status FROM events "
            "WHERE repo_key=? AND seq=? LIMIT 1",
            (repo_key, event_seq),
        )
        row = c.fetchone()
    if not row:
        return False
    issue_id, event_type, agent_type, status = row
    if str(issue_id or "") != f"#{ident}":
        return False
    if str(event_type or "") not in _HANDOFF_EVENT_TYPES:
        return False
    if str(agent_type or "").strip() != target_agent:
        return False
    if str(status or "").strip().lower() in _REUSED_EVENT_INVALID_STATUSES:
        return False
    return True


def _reused_handoff_seq(repo_key: str, ident: str, target_agent: str, since) -> int:
    if since is None:
        return 0
    db, lock = _rt()
    with lock:
        c = db.cursor()
        placeholders = ",".join("?" * len(_HANDOFF_EVENT_TYPES))
        c.execute(
            f"SELECT reason, created_at FROM event_skipped WHERE repo_key=? "
            f"AND issue_id=? AND event_type IN ({placeholders}) "
            f"ORDER BY id DESC LIMIT ?",
            (repo_key, f"#{ident}", *_HANDOFF_EVENT_TYPES,
             _HANDOFF_EVENT_SCAN_LIMIT),
        )
        rows = c.fetchall() or []
    for reason, created in rows:
        dt = _parse_dt_safe(created)
        if dt is None or dt < since:
            continue
        prefix, _sep, seq_raw = str(reason or "").partition(":")
        if prefix not in _DEDUP_REUSE_REASON_PREFIXES:
            continue
        try:
            event_seq = int(seq_raw)
        except (TypeError, ValueError):
            log.debug(f"handoff dedup: non-integer seq skipped: {seq_raw!r}")
            continue
        if _reused_handoff_event_valid(repo_key, ident, target_agent, event_seq):
            return event_seq
    return 0


def _commands(repo_key: str, ident: str) -> list[str]:
    """三条出口的可执行命令模板（环境变量为 agent 工位已注入的约定变量）。

    下一棒由 agent 判断：a2a 目标只留占位符，平台不注入场景 `next` 节点名。
    """
    try:
        from src.kernel.repo_key import from_repo_key

        repo_full = from_repo_key(repo_key) or ""
    except Exception as e:
        log.debug(f"[handoff-guard] repo_full failed repo={repo_key}: {e}")
        repo_full = ""
    a2a = (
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


def _guidance(node_id: str, *, intermediate: bool = False) -> str:
    """续跑指引：缺交接时给出交接三出口；中间态结束时先续接原任务。"""
    exits = (
        "  1) 交下一棒（推荐）：调用 grape a2a handoff，agent 填你判断的下一站；\n"
        "     若返回 skipped（下游在跑/门禁拦截），不要重试，直接做 2)。\n"
        "  2) 挂待审核：grape issues pending-review，把后续决定交给人——\n"
        "     是否继续推进、是否结束本单，都由负责人定，写清需要人确认什么；\n"
        "  3) 挂待澄清：grape issues awaiting-input，写清需要用户回答什么才能继续。\n"
    )
    if intermediate:
        return (
            f"[续跑续接] 上一轮执行（节点 {node_id or '-'}）在任务尚未完成时结束，"
            "例如仍在等待后台命令；平台没有收到交接动作，也没有把任务判为完成。"
            "上一轮的工作区与进度快照已保留，请接着原任务继续，不要重做已完成部分。\n"
            "确认任务真正完成后，再按下面三选一完成交接：\n" + exits +
            "在此之前继续原任务，不要把未完成状态直接挂待审核。"
        )
    return (
        f"[交接校验] 本任务（节点 {node_id or '-'}）已经收尾，但没有检测到任何交接动作。"
        "下一棒不会自己启动，直接结束 = 这条链停在这里。\n"
        "下一棒交给谁由你判断，平台不替你指定；确实没有后续动作时，就交给人来收尾。\n"
        "结束前必须按下面三选一完成交接：\n" + exits +
        "现在不要结束本次会话，先执行上面其中一条命令。"
    )


# 等待后台命令的中间态流结束信号：模型已输出进度说明但任务未完成（无结构化收尾）。
_INTERMEDIATE_TEXT_PATTERNS = (
    re.compile(r"(?:仍在|正在|继续).{0,24}(?:后台|运行|执行|安装|构建|等待)", re.I),
    re.compile(r"后台.{0,24}(?:进行|运行|执行|安装|构建|任务)", re.I),
    re.compile(r"(?:完成后|稍后|待.{0,12}完成).{0,12}(?:继续|接着|再)", re.I),
    re.compile(
        r"\b(?:in\s+the\s+background|running\s+in\s+(?:the\s+)?background|"
        r"still\s+(?:running|installing|building|executing)|"
        r"will\s+continue|continue\s+after|waiting\s+for\s+\S+\s+to\s+"
        r"(?:finish|complete)|once\s+\S+\s+completes|while\s+\S+\s+"
        r"(?:runs|installs|builds))\b",
        re.I,
    ),
)
_PREMATURE_END_MARK = "[PREMATURE_END_TURN]"
_FINAL_SEGMENT_MARKERS = re.compile(
    r"(?:任务已完成|实现已完成|已完成实现|全部完成|已全部完成|交付完成|"
    r"已提交\s*PR|全部测试通过|已通过全部测试|结论[:：]|"
    r"\b(?:task\s+completed?|all\s+done|completed\s+successfully)\b)", re.I)


def is_intermediate_stream_end(result_text: str = "", *, structured_output=None,
                               exit_code=0, task_errors=None) -> bool:
    """流结束是否属于「中间态」（等待后台命令/疑似提前结束）而非任务真正完成。

    中间态不进入缺交接校验回队（不以「任务已收尾」启动新一轮），改为续接原任务。
    结构化完成记录优先判完成；PREMATURE_END 标记或明确的等待后台/稍后继续进度
    文案判中间态，但带明确终态结论的句段不按进度文案误判。失败退出（非 0）不归此路径。
    """
    if exit_code not in (0, None):
        return False
    if isinstance(structured_output, dict) and (
            structured_output.get("actions") or structured_output.get("conclusion")):
        return False
    text = str(result_text or "")
    if _PREMATURE_END_MARK in text:
        return True
    for entry in (task_errors or []):
        try:
            raw = (entry if isinstance(entry, str)
                   else json.dumps(entry, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            raw = str(entry)
        if _PREMATURE_END_MARK in raw or "premature_end" in raw:
            return True
    for seg in re.split(r"[。！？!?\n]+", text):
        if not seg.strip() or _FINAL_SEGMENT_MARKERS.search(seg):
            continue
        if any(_p.search(seg) for _p in _INTERMEDIATE_TEXT_PATTERNS):
            return True
    return False


def _has_intermediate_marker(task: dict, row_errors=None) -> bool:
    entries = _error_entries(row_errors if row_errors is not None
                             else (task or {}).get("errors"))
    return any(isinstance(e, dict) and e.get("error_code") == INTERMEDIATE_RESUME_CODE
               for e in entries)


def _intermediate_attempt(task: dict, row_errors=None) -> int:
    entries = _error_entries(row_errors if row_errors is not None
                             else (task or {}).get("errors"))
    attempt = 0
    for e in entries:
        if isinstance(e, dict) and e.get("error_code") == INTERMEDIATE_RESUME_CODE:
            try:
                attempt = max(attempt, int(e.get("attempt") or 0))
            except (TypeError, ValueError):
                attempt = max(attempt, 1)
    return attempt


# 中间态续接次数上限（防识别过宽无限回队；超限后交给缺交接闸门收口）。
# Env GRAPE_MAX_INTERMEDIATE_RESUMES overrides (default 3).
# Decided: 对齐既有任务恢复上限 3（runtime.py:3487 RECOVER_MAX_ATTEMPTS），调整走 env。
# See docs/issue-7793/pending-values.md.
MAX_INTERMEDIATE_RESUMES = 3
_mir_raw = os.environ.get("GRAPE_MAX_INTERMEDIATE_RESUMES")
if _mir_raw and str(_mir_raw).strip():
    try:
        _mir_val = int(float(_mir_raw))
    except (TypeError, ValueError, OverflowError):
        log.warning(f"GRAPE_MAX_INTERMEDIATE_RESUMES={_mir_raw!r} is not numeric, using 3")
    else:
        if _mir_val < 1:
            log.warning(f"GRAPE_MAX_INTERMEDIATE_RESUMES={_mir_raw!r} < 1, using 1")
            _mir_val = 1
        MAX_INTERMEDIATE_RESUMES = _mir_val


def _skill_context_text(task: dict, row: dict) -> str:
    agent = str((row or {}).get("agent_type") or (task or {}).get("agent_type") or "")
    skill = str((row or {}).get("skill") or (task or {}).get("skill") or "")
    repo = _repo_full(str((task or {}).get("repo_key") or ""))
    ident = _issue_ident((task or {}).get("issue_id"))
    bits = []
    if agent:
        bits.append(f"节点={agent}")
    if skill:
        bits.append(f"技能={skill}")
    if repo:
        bits.append(f"仓库={repo}")
    if ident:
        bits.append(f"Issue=#{ident}")
    return ("[任务上下文] " + "；".join(bits) + "。") if bits else ""


def _compose_resume_prompt(task: dict, row: dict, guidance: str, *,
                           intermediate: bool = False) -> str:
    """续跑 prompt = 原任务 prompt + 技能上下文 + 续跑指引（指引只追加不替换）。"""
    original = str((row or {}).get("prompt") or (task or {}).get("prompt") or "")
    if guidance and guidance in original:
        return original
    parts = []
    if original.strip():
        parts.append(original.rstrip())
    ctx = _skill_context_text(task, row)
    if ctx:
        parts.append(ctx)
    if not parts:
        parts.append("[原任务] 继续完成上一轮未完成的任务。")
    if intermediate:
        parts.append(
            "上一轮执行尚未完成（例如等待后台命令），工作区与进度快照已保留；"
            "请从已有进度继续，不要重做已完成部分。")
    if guidance:
        parts.append(guidance)
    return "\n\n".join(parts)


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
        from src.kernel.delivery_mode import (
            DELIVERY_MODE_CODE_PR, delivery_mode_from_payload,
        )
        from src.kernel.sha_snapshot import (
            EMPTY_REPO_FIELD, SNAPSHOT_FIELD, SNAPSHOT_NOT_APPLICABLE_FIELD,
            SNAPSHOT_UNRESOLVED_FIELD,
        )
        _evt_payload = _event_payload(repo_key, seq)
        _evt_mode = delivery_mode_from_payload(_evt_payload)
        if (_evt_payload.get(SNAPSHOT_UNRESOLVED_FIELD)
                and not str(_evt_payload.get(SNAPSHOT_FIELD) or "").strip()
                and not bool(_evt_payload.get(EMPTY_REPO_FIELD))
                and not bool(_evt_payload.get(SNAPSHOT_NOT_APPLICABLE_FIELD))
                and _evt_mode in ("", DELIVERY_MODE_CODE_PR)):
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

        if _waits_for_dispatch(node):
            report["reason"] = "wait_for_dispatch"
            return report

        if _handoff_event_exists(repo_key, ident, seq):
            report["status"] = STATUS_OK
            report["reason"] = "a2a_event"
            return report
        _since = _parse_dt_safe(task.get("started_at") or task.get("created_at"))
        if _handoff_event_since(repo_key, ident, _since):
            report["status"] = STATUS_OK
            report["reason"] = "a2a_event_since_start"
            return report
        _reused_seq = _reused_handoff_seq(repo_key, ident, target_agent, _since)
        if _reused_seq > 0:
            report["status"] = STATUS_OK
            report["reason"] = "a2a_event_reused"
            report["reused_seq"] = _reused_seq
            return report

        report["status"] = STATUS_MISSING
        report["reason"] = "no_handoff"
        report["commands"] = _commands(repo_key, ident)
        report["guidance"] = _guidance(agent_type)
        return report
    except Exception as e:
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
    except Exception:
        log.debug("suppressed exception")
    if not owner or not repo:
        return ""
    from urllib.parse import quote

    return f"{base}/app/{quote(owner)}/{quote(repo)}/#event/{seq}"


def _public_base() -> str:
    try:
        from src.domains.mgmt.public import meta_value

        base = str(meta_value("web_base_url") or "").strip().rstrip("/")
        return base if _is_public_base(base) else ""
    except Exception:
        return ""


def _is_public_base(base: str) -> bool:
    if not base or not base.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(base).hostname or "").lower()
    except Exception:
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
    except Exception as e:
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
    except Exception as e:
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
    except Exception as e:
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
    except Exception as e:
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
                    log.debug("suppressed exception")
        _store_resume_entry(task_id, {
            "error_code": HANDOFF_RECOVERED_CODE,
            "from": report.get("reason") or "",
            "attempt": last_attempt,
            "at": _now_iso(),
        }, drop_codes=frozenset({HANDOFF_RESUME_SKIPPED_CODE}))
        log.info(f"[handoff-guard] handoff recovered task={task_id} "
                 f"from={report.get('reason')} attempt={last_attempt}")
        return True
    except Exception as e:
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
    except Exception as e:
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


def _task_row(task_id: str) -> dict:
    db, _lock = _rt()
    row = db.cursor().execute(
        "SELECT id, status, runtime_id, runtime_session_id, issue_session_id, "
        "errors, started_at, agent_type, repo_key, prompt, skill FROM agent_tasks "
        "WHERE id=?",
        (task_id,)).fetchone()
    if not row:
        return {}
    cols = ("id", "status", "runtime_id", "runtime_session_id", "issue_session_id",
            "errors", "started_at", "agent_type", "repo_key", "prompt", "skill")
    return dict(zip(cols, row))


def _error_entries(raw) -> list:
    try:
        from src.domains.runtime.engine.transient_retry import parse_task_errors

        return parse_task_errors(raw)
    except Exception:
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
        except Exception:
            return "", "engine_no_resume"
    return "ok", ""


def _engine_name(runtime_id) -> str:
    if not runtime_id:
        return ""
    try:
        from src.domains.runtime.engine.instances import runtime_instance_name

        return runtime_instance_name(runtime_id) or ""
    except Exception:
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
    except Exception as e:
        log.debug(f"[handoff-guard] issue session pointer read failed: {e}")
        return row.get("runtime_session_id") or ""


def _make_resume_precheck(task: dict, task_id: str, svc, db):
    """回队前终检（会话占用/交棒已完成），供 requeue_task 在锁内调用。

    返回 (precheck, state)：state["reason"] 记录拒绝原因，交给调用方区分
    session_busy / handoff_ok / requeue_failed。
    """
    state = {"reason": ""}

    def _precheck() -> bool:
        if not _session_free(svc, task_id, db):
            state["reason"] = "session_busy"
            return False
        rep = check_task_handoff(task)
        if str(rep.get("status") or "") == STATUS_OK:
            state["reason"] = "handoff_ok"
            return False
        state["reason"] = ""
        return True

    return _precheck, state


def _requeue_resume(task: dict, task_id: str, row: dict, guidance: str, *,
                    intermediate: bool = False):
    """Shared requeue core for resume_missing_handoff / resume_intermediate_stream_end.

    Returns (requeued, pointer, pre_state). Callers own pre-checks, skip
    handling, marker writing and failure/success logging.
    """
    from src.domains.runtime.engine import service as svc

    pointer = _issue_session_pointer(task, row)
    started_at = row.get("started_at") or ""
    db, _domain_lock = _rt()
    precheck, pre_state = _make_resume_precheck(task, task_id, svc, db)
    resume_prompt = _compose_resume_prompt(task, row, guidance,
                                           intermediate=intermediate)
    requeued = svc.requeue_task(
        task_id, force=True, expect_started_at=started_at or None,
        resume_prompt=resume_prompt, resume_session_id=pointer or None,
        resume_precheck=precheck)
    return requeued, pointer, pre_state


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

        requeued, pointer, pre_state = _requeue_resume(
            task, task_id, row, guidance)
        if not requeued:
            reason = pre_state.get("reason") or ""
            if reason == "session_busy":
                _mark_resume_skipped(task_id, "session_busy")
                return {"started": False, "reason": "session_busy"}
            if reason == "handoff_ok":
                log.info(f"[handoff-guard] resume skipped task={task_id}: handoff ok")
                return {"started": False, "reason": "handoff_ok"}
            _mark_resume_skipped(task_id, "requeue_failed")
            log.info(f"[handoff-guard] resume requeue failed task={task_id}")
            return {"started": False, "reason": "requeue_failed"}
        _append_resume_marker(task, source)
        log.warning(f"[handoff-guard] resume scheduled task={task_id} source={source} "
                    f"engine={engine_name or '-'} pointer={bool(pointer)}")
        return {"started": True}
    except Exception as e:
        log.warning(f"[handoff-guard] resume failed task={task_id}: {e}")
        _mark_resume_skipped(task_id, "requeue_failed")
        return {"started": False, "reason": "requeue_failed"}




def resume_intermediate_stream_end(task: dict, report: dict, *,
                                   source: str = "stream_end") -> dict:
    """Issue #7760：中间态流结束续接原任务（不计入缺交接次数、不升级告警）。

    与 resume_missing_handoff 同构（保留原会话指针 + 回队同事务写 prompt），但
    prompt 为「原任务 prompt/技能上下文 + 续接指引」，标记独立，
    上限 MAX_INTERMEDIATE_RESUMES 次后交由缺交接闸门收口。
    """
    task_id = str((task or {}).get("id") or "")
    if not task_id:
        return {"started": False, "reason": "status_not_active"}
    try:
        row = _task_row(task_id)
        if not row:
            return {"started": False, "reason": "status_not_active"}
        attempt = _intermediate_attempt(task, row.get("errors"))
        if attempt >= MAX_INTERMEDIATE_RESUMES:
            log.info(f"[handoff-guard] intermediate resume limit reached task={task_id} "
                     f"attempt={attempt}")
            return {"started": False, "reason": "intermediate_limit"}
        engine_name = _engine_name(row.get("runtime_id"))
        _ok, skip = _resume_reason(engine_name, row)
        if skip:
            log.info(f"[handoff-guard] intermediate resume skipped task={task_id} "
                     f"reason={skip} engine={engine_name or '-'}")
            return {"started": False, "reason": skip}

        node = str((report or {}).get("node") or row.get("agent_type") or "")
        guidance = _guidance(node, intermediate=True)
        requeued, pointer, pre_state = _requeue_resume(
            task, task_id, row, guidance, intermediate=True)
        if not requeued:
            reason = pre_state.get("reason") or ""
            if reason in ("session_busy", "handoff_ok"):
                if reason == "handoff_ok":
                    log.info(f"[handoff-guard] intermediate resume skipped "
                             f"task={task_id}: handoff ok")
                return {"started": False, "reason": reason}
            log.info(f"[handoff-guard] intermediate resume requeue failed "
                     f"task={task_id}")
            return {"started": False, "reason": "requeue_failed"}
        original = str(row.get("prompt") or (task or {}).get("prompt") or "")
        try:
            _store_resume_entry(task_id, {
                "error_code": INTERMEDIATE_RESUME_CODE, "attempt": attempt + 1,
                "source": source, "at": _now_iso(),
                "prompt_chars": len(original),
                "prompt_sha256_12": _digest12(original),
            })
        except Exception as _me:
            log.warning(f"[handoff-guard] intermediate resume marker write failed "
                        f"task={task_id} attempt={attempt + 1}: {_me}")
        log.warning(f"[handoff-guard] intermediate stream end resumed task={task_id} "
                    f"source={source} attempt={attempt + 1} engine={engine_name or '-'} "
                    f"pointer={bool(pointer)}")
        return {"started": True}
    except Exception as e:  # noqa: BLE001 - 续接编排失败退回既有收尾闸门
        log.warning(f"[handoff-guard] intermediate resume failed task={task_id}: {e}")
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
        # 交接类标记保持保活（被挤出 = 续跑/计数闸门失效）
        pinned = [e for e in entries
                  if e.get("error_code") in HANDOFF_CARRY_CODES]
        rest = [e for e in entries
                if e.get("error_code") not in HANDOFF_CARRY_CODES]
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
    except Exception as e:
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
    except Exception as e:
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
    return (_has_resume_marker(task)
            or _has_intermediate_marker(task))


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

