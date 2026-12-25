from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.kernel.config import log
from src.domains.runtime.engine import liveness as _liveness_module
from src.domains.runtime.engine.no_progress_policy import (
    LONG_RUNNING_FACTOR,
    long_running_factor,
    tier_no_progress_threshold,
)


BLOCK_KIND_CREDENTIAL = "credential"
BLOCK_KIND_PERMISSION = "permission"
BLOCK_KIND_CONFIG = "missing_config"
BLOCK_KIND_WORKSPACE = "workspace"
BLOCK_KIND_ACCOUNT_SECURITY = "account_security"

_BLOCK_KIND_ERROR_CODE = {
    BLOCK_KIND_CREDENTIAL: "BLOCKED_CREDENTIAL",
    BLOCK_KIND_PERMISSION: "BLOCKED_PERMISSION",
    BLOCK_KIND_CONFIG: "BLOCKED_CONFIG",
    BLOCK_KIND_WORKSPACE: "BLOCKED_WORKSPACE",
    BLOCK_KIND_ACCOUNT_SECURITY: "ACCOUNT_SECURITY_BLOCKED",
}

_BLOCK_KIND_FIX_HINT = {
    BLOCK_KIND_CREDENTIAL: (
        "凭据失效或被撤销：请在仓库/账号设置中重新绑定 Token（设置页 → 凭据），"
        "确认 AGENT 可用的仓库级或全局凭据后重试。"),
    BLOCK_KIND_PERMISSION: (
        "平台返回 403 权限不足：请为机器人账号授予该仓库的读写/评论/PR 权限"
        "（仓库成员或组织权限），或切换到有权限的凭据后重试。"),
    BLOCK_KIND_CONFIG: (
        "缺少必要配置：请检查任务/仓库/技能配置（prompt、skill、repo_key、"
        "平台注册与环境变量）后重试。"),
    BLOCK_KIND_WORKSPACE: (
        "工作区不可用：请检查 git 工作区基线/分支占用/共享目录写权限，"
        "修复后重新派发。"),
    BLOCK_KIND_ACCOUNT_SECURITY: (
        "上游账号安全策略拦截回帖：请到该平台完成邮箱验证、开启两步验证或绑定"
        "第三方账号后重试（受影响账号见任务错误详情）。"),
}

# Issue 号（如 #401）不得被误判为 HTTP 401：`(?<!#)` 排除紧邻井号的数字。
# QA 复审（#4412 第二轮）：裸数字 401/403 过宽——"401 tests failed" 这类瞬时
# 构建/测试失败会被误判为 blocked 终态，阻断本可自动重试的失败。数字必须带
# 上下文（HTTP/status/error/code/exit code 前缀，或 401 Unauthorized 连写）。
_HTTP_401_RE = re.compile(
    r"(?<!#)(?:\b(?:http|status|error|code|response|request|api|exit)[\s_:-]*401\b"
    r"|\b401\s+unauthorized\b)",
    re.IGNORECASE)
_HTTP_403_RE = re.compile(
    r"(?<!#)(?:\b(?:http|status|error|code|response|request|api|exit)[\s_:-]*403\b"
    r"|\b403\s+forbidden\b)",
    re.IGNORECASE)
_CREDENTIAL_RE = re.compile(
    r"(?<!#)\b(?:unauthorized|invalid[\s_-]?token|token[\s_-]?(?:expired|revoked|missing)"
    r"|credential[\s_-]?(?:not[\s_-]?configured|unavailable|missing|expired)"
    r"|authentication failed|bad credentials|no[ _]token(?:[ _]available)?)\b",
    re.IGNORECASE)
_PERMISSION_RE = re.compile(
    r"(?<!#)\b(?:forbidden|permission[\s_-]?denied|insufficient[\s_-]?permission"
    r"|access[\s_-]?denied|no[\s_-]permission)\b",
    re.IGNORECASE)
_CONFIG_RE = re.compile(
    r"\b(?:not[\s_-]?configured|missing[\s_-]?(?:config|configuration|env|setting)"
    r"|skill not configured|prompt is empty|platform_not_registered"
    r"|dependency check failed|repo_key is empty|no repo token config)\b",
    re.IGNORECASE)
_WORKSPACE_RE = re.compile(
    r"\b(?:workspace_unavailable|worktree[\s_-]?(?:failed|unavailable)"
    r"|worktree_credential|git dir not found)\b",
    re.IGNORECASE)
# Issue #7006：阻塞归因要能定位「首个失败平台调用」——从错误文本里取出会话 token
# 失效码与触发它的 grape 子命令，写入 blocked_reason 供平台侧直接排障。
_PLATFORM_TOKEN_CODE_RE = re.compile(
    r"\b(TOKEN_REVOKED_OR_TASK_FINISHED|SNAPSHOT_EXPIRED|MISSING_TOKEN|TOKEN_REVOKED)\b")
_CLI_COMMAND_RE = re.compile(r"\bgrape\s+([a-z][a-z0-9_-]*(?:\s+[a-z][a-z0-9_-]*)?)")

# 错误文本压缩上限（结构化原因只保留可读要点，完整原文仍在 result_text/errors）
# B2 数值来源：对齐既有错误展示通道的单条预算（页面/IM 通知单条约 300 字符，
# 加 20 字符余量）；仓库既有同族上限 400/200 同口径（见 _BLOCK_STREAM_HINT_LIMIT）。
_BLOCK_MESSAGE_LIMIT = 320


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def classify_blocking_error(error: Any, *, exit_code: Optional[int] = None,
                            phase: str = "", agent_type: str = "",
                            engine: str = "") -> Optional[Dict[str, Any]]:
    text = str(error or "")
    if not text.strip():
        return None
    kind = ""
    http_status = 0
    # Issue #6026：账号安全策略拦截优先于 4xx/凭据/权限分类（文案特征而非状态码）。
    try:
        from src.kernel.account_security import is_account_security_blocked
        if is_account_security_blocked(None, text):
            kind, http_status = BLOCK_KIND_ACCOUNT_SECURITY, 0
    except Exception as e:  # noqa: BLE001 - 分类失败走既有判定
        log.debug(f"stall_observe: account security classify skipped: {e}")
    if not kind:
        # Issue #7006：平台会话 token 失效码（SNAPSHOT_EXPIRED 等）本身即凭据失效，
        # 不应要求同时带 HTTP 401/unauthorized 才归因——现场首个失败调用常只回错误码。
        # 但错误码文本里没有 HTTP 状态，不得据此合成 401（编造归因）；http_status
        # 保持 0，detail 只写实际出现的错误码/子命令。
        if _HTTP_401_RE.search(text) or _CREDENTIAL_RE.search(text):
            kind, http_status = BLOCK_KIND_CREDENTIAL, 401
        elif _PLATFORM_TOKEN_CODE_RE.search(text):
            kind = BLOCK_KIND_CREDENTIAL
        elif _HTTP_403_RE.search(text) or _PERMISSION_RE.search(text):
            kind, http_status = BLOCK_KIND_PERMISSION, 403
        elif _WORKSPACE_RE.search(text):
            kind = BLOCK_KIND_WORKSPACE
        elif _CONFIG_RE.search(text):
            kind = BLOCK_KIND_CONFIG
    if not kind:
        return None
    message = re.sub(r"\s+", " ", text).strip()[:_BLOCK_MESSAGE_LIMIT]
    reason = {
        "schema": "grape.blocked_reason.v1",
        "kind": kind,
        "http_status": http_status,
        "error_code": _BLOCK_KIND_ERROR_CODE[kind],
        "message": message,
        "phase": str(phase or ""),
        "agent_type": str(agent_type or ""),
        "engine": str(engine or ""),
        "exit_code": exit_code,
        "fix_hint": _BLOCK_KIND_FIX_HINT[kind],
        "retryable": False,
        "detected_at": _iso_now(),
    }
    # Issue #7006：首个失败平台调用的归因（HTTP 状态 + 平台错误码 + CLI 子命令）。
    _code_m = _PLATFORM_TOKEN_CODE_RE.search(text)
    if _code_m:
        reason["platform_error_code"] = _code_m.group(1)
    _cli_m = _CLI_COMMAND_RE.search(text)
    if _cli_m:
        reason["cli_command"] = "grape " + _cli_m.group(1)
    _detail_parts = []
    if http_status:
        _detail_parts.append(f"HTTP {http_status}")
    if reason.get("platform_error_code"):
        _detail_parts.append(str(reason["platform_error_code"]))
    if reason.get("cli_command"):
        _detail_parts.append(str(reason["cli_command"]))
    if _detail_parts:
        reason["detail"] = " / ".join(_detail_parts)
    if "prompt is empty" in text:
        _ps = re.search(r"prompt_source=([A-Za-z_]+)", text)
        if _ps:
            reason["prompt_source"] = _ps.group(1)
        _fm = re.search(r"fallback_missed_reason=([^)]*)", text)
        if _fm:
            reason["fallback_missed_reason"] = _fm.group(1).strip()
    _metrics_blocked_inc(kind)
    if kind == BLOCK_KIND_CREDENTIAL:
        reason["rebind_url"] = "/#settings"
    return reason


def build_blocked_notification_text(reason: Dict[str, Any], *, repo_key: str = "",
                                    issue_number: Any = 0) -> str:
    ref = f"{repo_key}#{issue_number}" if repo_key else f"#{issue_number}"
    return (
        f"⛔ 任务已阻塞：{ref}\n"
        f"- 类型：{reason.get('kind')}（{reason.get('error_code')}）\n"
        f"- 阶段：{reason.get('phase') or 'unknown'} · 引擎：{reason.get('engine') or 'unknown'}\n"
        f"- 原因：{reason.get('message') or ''}\n"
        + (f"- 失败调用：{reason.get('detail')}\n" if reason.get("detail") else "")
        + f"- 修复指引：{reason.get('fix_hint') or ''}\n"
        f"- 修复后可在 Issue 事件上「重置并重试」，将保留 Issue/PR/输入与历史 attempt。"
    )



PHASE_QUEUED = "queued"
PHASE_PICKED = "picked"
PHASE_WORKSPACE = "workspace_ready"
PHASE_CLI = "cli_started"
PHASE_MODEL = "waiting_model"
PHASE_TOOL = "tool_exec"
PHASE_DONE = "done"

PHASE_ORDER = (PHASE_QUEUED, PHASE_PICKED, PHASE_WORKSPACE, PHASE_CLI, PHASE_MODEL, PHASE_TOOL)

#: 视为「有效进展」的消息类型：**单源**，直接取 `liveness.EFFECTIVE_PROGRESS_EVENT_TYPES`
#: （工具调用 + 消息产出；不含 reasoning / step_* / heartbeat）。reasoning 只单独记年龄、
#: 由判据侧按有界豁免处理；若把 reasoning 计入有效进展，持续推理会让
#: `effective_silent_sec` 恒为 0，有界豁免失效、reasoning 空转永不判停摆。
EFFECTIVE_PROGRESS_TYPES = _liveness_module.EFFECTIVE_PROGRESS_EVENT_TYPES

#: 长耗时工具特征：命中时用放大阈值，避免静默长计算被误判 stalled。
_LONG_RUNNING_TOOL_TOKENS = (
    "terraform", "apply", "build", "compile", "make ", "npm install", "npm ci",
    "pip install", "pytest", "cargo build", "docker build", "gradle", "mvn ",
    "deploy", "test", "integrate",
)
# B2 数值来源（架构守护整改 2026-11-28）：4x 放大系数为策略上界——长耗时构建
# 类命令（terraform/build/cargo 等）按经验可到常规步骤的数倍，4x 取保守上界
# 避免把慢编译误判为 stalled。<undecided: 需要长耗时工具命令占比的生产采样
# 来校准；列入本 PR Pending decisions 待复核人签署>
# 与 liveness 的「工具在飞」上限同一倍数（架构复审 R2：不另立第三个数）。
LONG_RUNNING_THRESHOLD_FACTOR = float(_liveness_module.TOOL_IN_FLIGHT_MAX_FACTOR)

_TS_PARSE_FALLBACK = object()


def _parse_ts(value: Any) -> Optional[float]:
    if not value:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        return float(parse_dt(str(value)))
    except Exception:
        return None


def _phase_chain(task: Dict[str, Any], messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    status = str(task.get("status") or "").lower()
    types = {str(m.get("type") or "") for m in messages if isinstance(m, dict)}
    _picked = ("dispatched", "running", "pending_self_report", "completed", "failed",
               "timeout_failed", "cancelled", "blocked")
    reached = {PHASE_QUEUED}
    if status in _picked:
        reached.add(PHASE_PICKED)
    if status in ("running", "pending_self_report", "completed", "failed",
                  "timeout_failed", "cancelled", "blocked") and (task.get("cwd") or task.get("started_at")):
        reached.add(PHASE_WORKSPACE)
    if types or status in ("running", "completed", "failed", "timeout_failed", "blocked"):
        reached.add(PHASE_CLI)
    if types & {"text", "reasoning", "step_finish", "done"}:
        reached.add(PHASE_MODEL)
    if types & {"tool_use", "tool_result"}:
        reached.add(PHASE_TOOL)
    if status in ("completed",):
        reached.add(PHASE_DONE)

    active = ""
    if status not in ("completed", "failed", "timeout_failed", "cancelled", "blocked"):
        for p in reversed(PHASE_ORDER):
            if p in reached:
                active = p
                break
    chain = []
    for p in PHASE_ORDER + (PHASE_DONE,):
        if p == PHASE_DONE:
            if PHASE_DONE in reached:
                chain.append({"phase": p, "status": "completed"})
            continue
        if p == active:
            chain.append({"phase": p, "status": "active"})
        elif p in reached:
            chain.append({"phase": p, "status": "completed"})
        else:
            chain.append({"phase": p, "status": "pending"})
    return chain


def _message_ts(m: Dict[str, Any]) -> Optional[float]:
    return _parse_ts(m.get("created_at"))


#: 写文件型工具名（内容字段是数据，不参与长驻进程关键字扫描）。精确名匹配，
#: 不用子串：`dispatch` 含 `patch`、`migration` 含 `edit` 之类不得被误判为写工具。
_WRITE_TOOL_NAMES = frozenset({
    "write", "write_file", "writefile", "write_to_file",
    "edit", "edit_file", "editfile", "replace_in_file",
    "patch", "apply_patch", "create", "create_file", "createfile",
    "str_replace_editor", "multi_edit", "multiedit",
})


def _is_write_tool(tool_l: str) -> bool:
    return tool_l.rsplit(".", 1)[-1] in _WRITE_TOOL_NAMES


def _tool_use_scan_blob(tool: Any, input_json: Any) -> str:
    tool_l = str(tool or "").strip().lower()
    data: Any = input_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = None
    if isinstance(data, dict):
        if _is_write_tool(tool_l):
            return tool_l
        cmd = data.get("command") or data.get("cmd")
        if isinstance(cmd, str) and cmd:
            try:
                from src.domains.runtime.agents.command_paths import (
                    command_for_process_scan,
                )
                return f"{tool_l} {command_for_process_scan(cmd)}".strip().lower()
            except Exception:
                return f"{tool_l} {cmd}".strip().lower()
    return f"{tool_l} {input_json or ''}".strip().lower()


#: 读侧卡片判「工具在飞」用的两类事件类型（与 liveness.TOOL_CALL_EVENT_TYPES 同族，
#: 这里只需要区分「开始」与「回执」）。
_TOOL_USE_TYPES = _liveness_module.TOOL_USE_EVENT_TYPES
_TOOL_RESULT_TYPES = _liveness_module.TOOL_RESULT_EVENT_TYPES


def compute_progress_snapshot(task: Dict[str, Any],
                              messages: Optional[Iterable[Dict[str, Any]]] = None,
                              runtime: Optional[Dict[str, Any]] = None,
                              *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
    now = float(now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp())
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    msgs.sort(key=lambda m: m.get("seq") or 0)

    last_effective = None
    last_reasoning = None
    last_effective_type = ""
    last_effective_tool = ""
    effective_count = 0
    long_running_hint = False
    for m in msgs:
        mtype = str(m.get("type") or "")
        ts = _message_ts(m)
        # Issue #6614：reasoning 的年龄单独记（判据用它决定有界豁免），但它**不算**
        # 有效进展（判据口径 #5222）——两者必须分开，否则卡片与判据方向相反。
        if mtype in _liveness_module.REASONING_EVENT_TYPES and ts is not None:
            if last_reasoning is None or ts >= last_reasoning:
                last_reasoning = ts
        if mtype in EFFECTIVE_PROGRESS_TYPES:
            effective_count += 1
            if ts is not None and (last_effective is None or ts >= last_effective):
                last_effective = ts
                last_effective_type = mtype
                last_effective_tool = str(m.get("tool") or "")
            if mtype == "tool_use":
                blob = _tool_use_scan_blob(m.get("tool"), m.get("input_json"))
                if any(tok in blob for tok in _LONG_RUNNING_TOOL_TOKENS):
                    long_running_hint = True

    # 工具在飞事实：最新一条工具行是 tool_use → 仍在等回执；是回执 → 上一次已结束。
    # 脏时间行跳过继续往前看（与 liveness/task_activity 的容错同口径）。
    tool_open_since = None
    for _m in reversed(msgs):
        _mt = str(_m.get("type") or "")
        if _mt not in _TOOL_USE_TYPES and _mt not in _TOOL_RESULT_TYPES:
            continue
        _ts = _message_ts(_m)
        if _ts is None:
            continue
        tool_open_since = _ts if _mt in _TOOL_USE_TYPES else None
        break

    heartbeat = _parse_ts(task.get("heartbeat_at") or task.get("last_seen_at"))
    if heartbeat is None and runtime:
        heartbeat = _parse_ts(runtime.get("last_seen_at"))

    device_health = {"known": bool(runtime), "healthy": None, "status": "", "last_heartbeat_at": ""}
    if runtime:
        device_health.update({
            "healthy": bool(runtime.get("healthy")) if runtime.get("healthy") is not None else None,
            "status": str(runtime.get("status") or ""),
            "last_heartbeat_at": str(runtime.get("last_seen_at") or ""),
        })

    started = _parse_ts(task.get("started_at"))
    last_activity = last_effective
    if last_activity is None:
        last_activity = started
    silent_sec = max(0.0, now - last_activity) if last_activity is not None else None
    _judge_anchor = last_effective if last_effective is not None else started
    effective_silent_sec = (max(0.0, now - _judge_anchor)
                             if _judge_anchor is not None else None)

    return {
        "task_id": str(task.get("id") or ""),
        "status": str(task.get("status") or ""),
        "phase_chain": _phase_chain(task, msgs),
        "device_health": device_health,
        "log_connected": bool(msgs) and str(task.get("stream_ended") or "") != "1",
        "effective_progress": {
            "count": effective_count,
            "last_at": (datetime.fromtimestamp(last_effective, timezone.utc).isoformat()
                        if last_effective is not None else ""),
            "last_type": last_effective_type,
            "last_tool": last_effective_tool,
            "long_running_hint": long_running_hint,
            "tool_in_flight": tool_open_since is not None,
            "tool_in_flight_sec": (None if tool_open_since is None
                                    else round(max(0.0, now - tool_open_since))),
            "last_reasoning_sec": (None if last_reasoning is None
                                    else round(max(0.0, now - last_reasoning))),
        },
        "heartbeat_at": (datetime.fromtimestamp(heartbeat, timezone.utc).isoformat()
                         if heartbeat is not None else ""),
        "started_at": str(task.get("started_at") or ""),
        "silent_sec": None if silent_sec is None else round(silent_sec),
        "effective_silent_sec": None if effective_silent_sec is None else round(effective_silent_sec),
    }


# ── 配置（阈值/开关） ────────────────────────────────────────────────────
# B2 数值来源：随 liveness 的进展窗派生（原「600s 策略上界」已由本 PR 解耦——
# 进展窗跟任务侧基础阈值、心跳窗独立取值，两者不再同值）。
# <undecided: 同 liveness 待生产 stalled 分布采样后校准，待复核人签署>
# 直接派生自 liveness 的进展窗（同值同源），不再手写第三方数字。

DEFAULT_STALL_THRESHOLD_SEC = float(_liveness_module.default_progress_stall_seconds())
DEFAULT_STALL_OBSERVE_ENABLED = True
DEFAULT_BLOCKED_OBSERVE_ENABLED = True


def _positive(raw: Any) -> Optional[float]:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0 or v == float("inf"):
        return None
    return v


def _flag(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return None


def _task_env(task: Dict[str, Any]) -> Dict[str, str]:
    try:
        from src.domains.runtime.engine.task_timeout import _task_env as _te
        return _te(task)
    except Exception:
        return {}


def _config() -> Dict[str, Any]:
    try:
        from src.domains.runtime.engine.task_timeout import load_timeout_config
        return load_timeout_config()
    except Exception:
        return {}


def _section_entry(cfg: Dict[str, Any], section: str, key: str) -> Any:
    try:
        from src.domains.runtime.engine.task_timeout import _section_entry as _se
        return _se(cfg, section, key)
    except Exception:
        return None


def stall_threshold_sec(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None
                        ) -> Tuple[float, str]:
    cfg = _config() if cfg is None else cfg
    tenv = _task_env(task)
    v = _positive(tenv.get("RUNTIME_STALL_TIMEOUT"))
    if v is not None:
        return v, "task-env"

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    for section, key in (("per_skill", skill), ("per_repo", repo)):
        entry = _section_entry(cfg, section, key)
        if isinstance(entry, dict):
            v = _positive(entry.get("stall_timeout_sec"))
            if v is not None:
                return v, f"{section.replace('_', '-')}:{key}"
    v = _positive(cfg.get("stall_timeout_sec"))
    if v is not None:
        return v, "config"
    v = _positive(os.environ.get("RUNTIME_STALL_TIMEOUT"))
    if v is not None:
        return v, "env:RUNTIME_STALL_TIMEOUT"
    return DEFAULT_STALL_THRESHOLD_SEC, "default"


def stall_observe_enabled(task: Optional[Dict[str, Any]] = None,
                          cfg: Optional[Dict[str, Any]] = None) -> bool:
    cfg = _config() if cfg is None else cfg
    if task:
        v = _flag(_task_env(task).get("RUNTIME_STALL_OBSERVE_ENABLED"))
        if v is not None:
            return v
    v = _flag(cfg.get("stall_observe_enabled"))
    if v is not None:
        return v
    v = _flag(os.environ.get("RUNTIME_STALL_OBSERVE_ENABLED"))
    if v is not None:
        return v
    return DEFAULT_STALL_OBSERVE_ENABLED


def blocked_observe_enabled(cfg: Optional[Dict[str, Any]] = None) -> bool:
    cfg = _config() if cfg is None else cfg
    v = _flag(cfg.get("blocked_observe_enabled"))
    if v is not None:
        return v
    v = _flag(os.environ.get("RUNTIME_BLOCKED_OBSERVE_ENABLED"))
    if v is not None:
        return v
    return DEFAULT_BLOCKED_OBSERVE_ENABLED


def effective_threshold(snapshot: Dict[str, Any], base_threshold: float,
                        task: Optional[Dict[str, Any]] = None) -> float:
    if snapshot.get("effective_progress", {}).get("long_running_hint"):
        # 放大系数按任务类型取：长耗时任务的基础阈值已含放宽量，系数为 1；
        # 其余任务在长命令静默时按 4x 放大。不传 task 按未归类 4x 处理。
        factor = (long_running_factor(task) if task is not None
                  else LONG_RUNNING_FACTOR)
        return float(base_threshold) * float(factor)
    return float(base_threshold)



STALL_REASON_NO_EFFECTIVE_PROGRESS = "no_effective_progress"
STALL_REASON_HEARTBEAT_ONLY = "heartbeat_without_progress"
STALL_REASON_LOG_ONLY = "log_without_progress"

#: 停滞原因 → 卡片可读文案（Issue #5453：卡片「原因」字段单一来源）。
STALL_REASON_LABELS = {
    STALL_REASON_HEARTBEAT_ONLY: "心跳正常但无有效进展",
    STALL_REASON_LOG_ONLY: "仅日志连接、无有效进展",
    STALL_REASON_NO_EFFECTIVE_PROGRESS: "无有效进展（疑似停摆）",
}

#: 形态②「结果含提问但未进 awaiting_input」文本启发式（保守、可解释；宁可少报）。
_QUESTION_MARKERS = (
    "请确认", "请选择", "请提供", "请告诉我", "请问", "需要你", "需要确认",
    "是否", "你希望", "你想要", "确认一下", "需要补充",
)


def result_looks_like_question(text: Any) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    tail = s.rstrip("。.!！；; \n\t\r")
    if tail.endswith(("?", "？")):
        return True
    tail = tail[-500:]
    return any(m in tail for m in _QUESTION_MARKERS)


def evaluate_stall(snapshot: Dict[str, Any], *, threshold_sec: float,
                   now_epoch: Optional[float] = None) -> Dict[str, Any]:
    out = {"stalled": False, "reason": "", "effective_silent_sec": None,
           "threshold_sec": float(threshold_sec), "signal": ""}
    status = str(snapshot.get("status") or "").lower()
    if status not in ("running", "pending_self_report"):
        return out
    silent = snapshot.get("effective_silent_sec")
    if silent is None:
        return out
    out["effective_silent_sec"] = silent
    if silent < float(threshold_sec):
        return out
    # Issue #5222/#6614：读侧卡片与判据同口径——reasoning 仍在阈值内输出、且有效
    # 进展未超豁免上限时，卡片不得反报「停摆」（方向不得反转）。
    _ep = snapshot.get("effective_progress") or {}
    _reasoning_age = _ep.get("last_reasoning_sec")
    if _reasoning_age is not None:
        if (float(_reasoning_age) < float(threshold_sec)
                and float(silent) < float(
                    _liveness_module.reasoning_exemption_max(threshold_sec))):
            out["signal"] = "reasoning still streaming (bounded exemption)"
            return out
    # Issue #6614：工具在飞期间没有新进展是正常的（长命令/长终端输出），在读侧
    # 卡片上也豁免——上限与任务侧同源（liveness.tool_in_flight_max），不另写一个界。
    _flight = _ep.get("tool_in_flight_sec")
    if _flight is not None:
        # 传入的阈值可能已在 effective_threshold() 里按 long_running_hint 放大过一次
        # （×LONG_RUNNING_THRESHOLD_FACTOR），此处不得再乘——否则读侧界变成 16×base，
        # 与任务侧 4×base 分叉（架构复审 R2）。
        _cap = (float(threshold_sec) if _ep.get("long_running_hint")
                else _liveness_module.tool_in_flight_max(threshold_sec))
        if float(_flight) < _cap:
            out["signal"] = "tool in flight, no effective progress yet"
            return out
    dh = snapshot.get("device_health") or {}
    log_connected = bool(snapshot.get("log_connected"))
    connected = bool(dh.get("healthy")) or log_connected
    out["stalled"] = True
    out["signal"] = "heartbeat+log connected, no effective progress" if connected \
        else "no effective progress"
    # QA 复审：reason 不能恒为 heartbeat_without_progress——按真实信号分档：
    # 设备心跳在 → heartbeat；仅日志连接 → log；两者皆无 → no effective。
    if bool(dh.get("healthy")):
        out["reason"] = STALL_REASON_HEARTBEAT_ONLY
    elif log_connected:
        out["reason"] = STALL_REASON_LOG_ONLY
    else:
        out["reason"] = STALL_REASON_NO_EFFECTIVE_PROGRESS
    return out


def build_stalled_notification_text(snapshot: Dict[str, Any], stall: Dict[str, Any], *,
                                    repo_key: str = "", issue_number: Any = 0,
                                    stage: str = "", reason: str = "") -> str:
    ref = f"{repo_key}#{issue_number}" if repo_key else f"#{issue_number}"
    last = (snapshot.get("effective_progress") or {}).get("last_at") or "无"
    _lines = [f"⏳ 任务疑似静默停摆：{ref}"]
    if stage:
        _lines.append(f"- 阶段：{stage}")
    _lines.append(
        f"- 有效进展已静默 {stall.get('effective_silent_sec')}s"
        f"（阈值 {stall.get('threshold_sec')}s）")
    if reason:
        _lines.append(f"- 停滞原因：{reason}")
    _lines.extend([
        f"- 最后有效进展：{last}",
        f"- 心跳：{snapshot.get('heartbeat_at') or '未知'}"
        f" · 设备健康：{(snapshot.get('device_health') or {}).get('status') or '未知'}",
        "- 说明：连接与心跳正常但 CLI 无有效输出；可在事件上「重置并重试」"
        "（保留 Issue/PR/输入与历史 attempt）。",
    ])
    return "\n".join(_lines)


def build_retry_url(task: Dict[str, Any]) -> str:
    try:
        from src.domains.runtime.handoff_guard import event_detail_url
        return event_detail_url(task or {})
    except Exception as e:
        log.debug(f"stall_observe: build retry url skipped: {e}")
        return ""


# ── 时间线留痕（events 表，幂等） ────────────────────────────────────────

EVENT_TYPE_BLOCKED = "runtime_blocked"
EVENT_TYPE_STALLED = "runtime_stalled"
EVENT_TYPE_RETRY = "runtime_retry"
# Issue #5474：派发失败段处置动作留痕（自愈/人工处置）。与上面三类同属系统
# 留痕族：不携带任务，执行归属在 payload.task_id / payload.event_seq 指向的原
# 事件/任务上，读侧按 trace 折叠口径与失败-成功链路关联。
EVENT_TYPE_DISPOSAL = "runtime_disposal"

DISPOSAL_ACTION_BASELINE_REALIGN = "baseline_realign"
DISPOSAL_ACTION_BASELINE_FAST_FORWARD = "baseline_fast_forward"
DISPOSAL_ACTION_WORKSPACE_RESET = "workspace_reset"

DISPOSAL_TRIGGER_AUTO = "auto"
DISPOSAL_TRIGGER_MANUAL = "manual"
DISPOSAL_ACTOR_SYSTEM = "system"


def record_observability_timeline(*, repo_key: str, issue_id: str, agent_type: str,
                                  event_type: str, summary: str, result: str = "",
                                  payload: Optional[Dict[str, Any]] = None,
                                  idempotency_key: str = "",
                                  status: str = "failed") -> int:
    if not repo_key:
        return 0
    try:
        from src.domains.runtime.event_store import append_event
        return int(append_event(
            repo_key, event_type, title=summary[:120], issue_id=issue_id or "",
            agent_type=agent_type or "", source="system", actor="grape-runtime",
            summary=summary[:500], payload=payload or {}, status=status,
            result=result or "", idempotency_key=idempotency_key or "") or 0)
    except Exception as e:  # noqa: BLE001 - 留痕失败不阻断主链路
        log.warning(f"stall_observe: timeline append failed type={event_type}: {e}")
        return 0


def build_disposal_payload(*, action_type: str, trigger: str, actor: str,
                           occurred_at: str = "", baseline_before: str = "",
                           baseline_after: str = "", head_before: str = "",
                           head_after: str = "", reason: str = "", source: str = "",
                           task_id: str = "", event_seq: Any = None,
                           failed_event_seq: Any = None,
                           extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ts = occurred_at or datetime.now(timezone.utc).isoformat()
    payload: Dict[str, Any] = {
        "action_type": str(action_type or ""),
        "trigger": str(trigger or ""),
        "actor": str(actor or ""),
        "occurred_at": ts,
        "baseline": {"before": str(baseline_before or ""),
                     "after": str(baseline_after or "")},
        "head": {"before": str(head_before or ""), "after": str(head_after or "")},
        "reason": str(reason or ""),
        "source": str(source or ""),
        "task_id": str(task_id or ""),
        "event_seq": event_seq,
        "failed_event_seq": failed_event_seq,
    }
    if extra:
        payload.update(extra)
    return payload


def record_disposal_timeline(*, repo_key: str, issue_id: str = "",
                             agent_type: str = "", action_type: str = "",
                             trigger: str = DISPOSAL_TRIGGER_AUTO,
                             actor: str = DISPOSAL_ACTOR_SYSTEM,
                             occurred_at: str = "", baseline_before: str = "",
                             baseline_after: str = "", head_before: str = "",
                             head_after: str = "", reason: str = "",
                             source: str = "", task_id: str = "",
                             event_seq: Any = None, failed_event_seq: Any = None,
                             summary: str = "", extra: Optional[Dict[str, Any]] = None,
                             idempotency_key: str = "") -> int:
    if not repo_key:
        return 0
    payload = build_disposal_payload(
        action_type=action_type, trigger=trigger, actor=actor,
        occurred_at=occurred_at, baseline_before=baseline_before,
        baseline_after=baseline_after, head_before=head_before,
        head_after=head_after, reason=reason, source=source, task_id=task_id,
        event_seq=event_seq, failed_event_seq=failed_event_seq, extra=extra)
    text = summary or (
        f"处置动作：{action_type or '-'} · trigger={trigger or '-'} · "
        f"actor={actor or '-'} · baseline {baseline_before or '-'}→"
        f"{baseline_after or '-'} · HEAD {head_before or '-'}→{head_after or '-'}")
    return record_observability_timeline(
        repo_key=repo_key, issue_id=issue_id or "", agent_type=agent_type or "",
        event_type=EVENT_TYPE_DISPOSAL, summary=text[:500], result=text,
        payload=payload, idempotency_key=idempotency_key or "", status="completed")



def dispatch_observability_notification(*, repo_key: str, issue_number: Any, kind: str,
                                        text: str, discriminator: str = "",
                                        issue_title: str = "", stage: str = "",
                                        stalled_minutes: float = 0, reason: str = "",
                                        question_text: str = "",
                                        retry_url: str = "",
                                        event_url: str = "") -> Dict[str, Any]:
    out = {"issue_owner": False, "repo_group": False, "channels": []}
    if not repo_key:
        return out
    try:
        from src.domains.runtime.im import notify as _notify
        try:
            _notify.notify_issue_event(
                repo_key, issue_number, kind, text, event_key=discriminator,
                event_url=event_url, issue_title=issue_title, stage=stage,
                stalled_minutes=stalled_minutes, reason=reason,
                question_text=question_text, retry_url=retry_url)
            out["issue_owner"] = True
            out["channels"].append("issue_owner")
        except Exception as _e:
            log.warning(f"stall_observe: issue notify failed: {_e}")
        try:
            _res = _notify.notify_repo_group(
                repo_key, kind, text, issue_number=int(issue_number or 0) if str(issue_number).isdigit() else 0,
                discriminator=discriminator, issue_title=issue_title, stage=stage,
                stalled_minutes=stalled_minutes, reason=reason,
                question_text=question_text, retry_url=retry_url,
                event_url=event_url)
            if isinstance(_res, dict) and int(_res.get("queued") or 0) > 0:
                out["repo_group"] = True
                out["channels"].append("repo_group")
        except Exception as _e:
            log.warning(f"stall_observe: repo group notify failed: {_e}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"stall_observe: notify import failed: {e}")
    return out


# ── 重试预览与幂等 ───────────────────────────────────────────────────────

def build_retry_preview(task: Dict[str, Any], *,
                        redo_from: str = "", new_task_id: str = "") -> Dict[str, Any]:
    attempts = task.get("attempts") or 0
    prompt = str(task.get("prompt") or "")
    prompt_digest = ""
    if prompt:
        import hashlib
        prompt_digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    redo = redo_from or str(task.get("status") or "failed")
    return {
        "preserved": {
            "issue_id": str(task.get("issue_id") or ""),
            "event_seq": task.get("event_seq"),
            "pr_number": str(task.get("pr_number") or task.get("PR_NUMBER") or ""),
            "input_prompt_digest": prompt_digest,
            "historical_attempts": int(attempts),
            "prior_task_id": str(task.get("id") or ""),
            "worktree_reused": bool(task.get("cwd")),
        },
        "redo": {
            "from": redo,
            "task_id": str(new_task_id or task.get("id") or ""),
            "started_at": str(task.get("started_at") or ""),
            "note": "工作区与已提交产物保留，仅重新执行未完成阶段",
        },
        "idempotency_key": retry_idempotency_key(task),
    }


def retry_idempotency_key(task: Dict[str, Any]) -> str:
    return "retry:{}:{}:{}".format(
        str(task.get("id") or ""), task.get("event_seq") or 0,
        int(task.get("attempts") or 0))


#: blocked 类错误码单源（QA：pipeline_status 读侧不得再各留一份字面量）。

_BLOCKED_ERROR_CODES = frozenset(_BLOCK_KIND_ERROR_CODE.values())
BLOCKED_ERROR_CODES = _BLOCKED_ERROR_CODES
_STALL_ERROR_CODES = frozenset({"STALL_DETECTED"})


def _append_task_error_entry(task_id: str, entry: Dict[str, Any], *,
                             episode: str, codes: frozenset) -> bool:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            try:
                errs = json.loads(row[0]) if row and row[0] else []
            except Exception:
                errs = [str(row[0])] if row and row[0] else []
            if not isinstance(errs, list):
                errs = [str(errs)]
            if any(isinstance(e, dict) and e.get("error_code") in codes
                   and e.get("episode") == episode for e in errs):
                return False
            errs.append(entry)
            # 与既有 errors 槽位口径一致：最多保留 5 条
            # （B2 数值来源：agent_tasks.errors 槽位历史保留条数，仓内既有口径）
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(errs[-5:]), task_id))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"stall_observe: append diagnostic failed task={task_id}: {e}")
            try:
                db.rollback()
            except Exception as _re:
                log.warning(f"stall_observe: rollback failed task={task_id}: {_re}")
            return False


def _append_blocked_diagnostic(task_id: str, reason: Dict[str, Any],
                               episode: str = "") -> bool:
    entry = {
        "error_code": reason.get("error_code"),
        "blocked": True,
        "episode": episode,
        "blocked_reason": reason,
    }
    return _append_task_error_entry(task_id, entry, episode=episode,
                                    codes=_BLOCKED_ERROR_CODES)


def maybe_handle_blocked_failure(task_id: str, task: Optional[Dict[str, Any]],
                                 error: Any, exit_code: Optional[int] = None) -> Optional[Dict[str, Any]]:
    try:
        if not blocked_observe_enabled():
            return None
        t = task or {}
        reason = classify_blocking_error(
            error, exit_code=exit_code,
            phase=str(t.get("event_type") or t.get("agent_type") or ""),
            agent_type=str(t.get("agent_type") or ""),
            engine=str(t.get("engine_name_snapshot") or t.get("engine") or ""))
        if not reason:
            return None
        tid = task_id or str(t.get("id") or "")
        episode = f"{t.get('started_at') or ''}:{int(t.get('attempts') or 0)}"
        if tid:
            # 幂等自洽（QA #4412）：同轮次已收口过 → 不再重复留痕/通知，
            # 否则迟到的重复失败上报会重复推送。
            if not _append_blocked_diagnostic(tid, reason, episode):
                log.info(f"stall_observe: blocked diagnostic already present "
                         f"task={tid}, skip duplicate timeline/notify")
                return reason
        repo_key = str(t.get("repo_key") or "")
        issue_id = str(t.get("issue_id") or "")
        issue_number = issue_id.lstrip("#") if issue_id else 0
        text = build_blocked_notification_text(
            reason, repo_key=repo_key, issue_number=issue_number)
        if repo_key:
            record_observability_timeline(
                repo_key=repo_key, issue_id=issue_id,
                agent_type=str(t.get("agent_type") or ""),
                event_type=EVENT_TYPE_BLOCKED,
                summary=f"任务阻塞：{reason.get('error_code')} · {reason.get('message')}",
                result=text,
                payload={"blocked_reason": reason, "task_id": tid,
                         "reason": str(reason.get("detail") or reason.get("message") or ""),
                         "detail": str(reason.get("detail") or "")},
                idempotency_key=f"blocked:{tid or repo_key}:"
                                f"{reason.get('error_code')}:{episode}")
        dispatch_observability_notification(
            repo_key=repo_key, issue_number=issue_number,
            kind="runtime_blocked", text=text,
            discriminator=f"{tid}:{reason.get('error_code')}",
            stage=str(t.get("agent_type") or t.get("skill") or ""),
            reason=str(reason.get("message") or reason.get("kind") or ""),
            retry_url=build_retry_url(t), event_url=build_retry_url(t))
        log.warning(f"stall_observe: task {tid} blocked kind={reason.get('kind')} "
                    f"code={reason.get('error_code')}")
        return reason
    except Exception as e:  # noqa: BLE001
        log.warning(f"stall_observe: blocked handling failed task={task_id}: {e}")
        return None



def _load_running_tasks(limit: int = 200) -> List[Dict[str, Any]]:
    from src.kernel.session_manager import db, db_lock
    cols = ("id", "event_seq", "repo_key", "issue_id", "agent_type", "skill", "status",
            "started_at", "cwd", "runtime_id", "env_extra", "errors")
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT id, event_seq, repo_key, issue_id, agent_type, skill, status, "
                "started_at, cwd, runtime_id, env_extra, errors FROM agent_tasks "
                "WHERE status IN ('running','pending_self_report') LIMIT ?", (int(limit),))
            rows = c.fetchall() or []
        except Exception as e:
            log.warning(f"stall_observe: running task scan failed: {e}")
            return []
    return [dict(zip(cols, r)) for r in rows]


def _load_task_messages(task_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    from src.domains.runtime import public as _rt_public
    try:
        return _rt_public.latest_task_messages(task_id, limit=limit)
    except Exception as e:
        log.warning(f"stall_observe: task messages load failed task={task_id}: {e}")
        return []


def _runtime_for(runtime_id: Any) -> Dict[str, Any]:
    from src.domains.runtime import public as _rt_public
    try:
        return _rt_public.runtime_snapshot(runtime_id)
    except Exception:
        return {}


#: running 任务错误流里出现阻塞类错误时的兜底观测（见 sweep 注释）。
# B2 数值来源：IM/通知单条字符预算上界（同族上限：_BLOCK_MESSAGE_LIMIT=320
# 页面错误行；两处同为「单条可读文本」预算口径，取整便于复核）。
_BLOCK_STREAM_HINT_LIMIT = 400


def _latest_blocking_error(messages: List[Dict[str, Any]],
                           task: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    if not blocked_observe_enabled():
        return None
    for m in reversed(messages):
        if not isinstance(m, dict) or str(m.get("type") or "") != "error":
            continue
        blob = " ".join(str(x) for x in (m.get("content"), m.get("tool"),
                                         m.get("input_json")) if x)
        if not blob.strip():
            continue
        reason = classify_blocking_error(
            blob[:_BLOCK_STREAM_HINT_LIMIT],
            phase=str((task or {}).get("event_type") or (task or {}).get("agent_type") or ""),
            agent_type=str((task or {}).get("agent_type") or ""),
            engine=str((task or {}).get("engine_name_snapshot")
                     or (task or {}).get("engine") or ""))
        if reason:
            reason["detected_at"] = str(m.get("created_at") or reason.get("detected_at"))
            return reason
        # Issue #4412（QA 第三轮）：最新一条 error 非阻塞类时继续向前扫描，
        # 避免更早的 401/403 被最新无关错误遮蔽而漏判。
        continue
    return None


def _append_stall_diagnostic(task_id: str, snapshot: Dict[str, Any], stall: Dict[str, Any],
                             episode_key: str) -> bool:
    entry = {
        "error_code": "STALL_DETECTED",
        "episode": episode_key,
        "task_id": task_id,
        # Issue #6745：挂起证据带阶段三元组，终态补偿不必再从文案推断。
        "phase": "stalled",
        "stalled": True,
        "retryable": True,
        "effective_silent_sec": stall.get("effective_silent_sec"),
        "threshold_sec": stall.get("threshold_sec"),
        "last_effective_at": (snapshot.get("effective_progress") or {}).get("last_at"),
        "phase_chain": snapshot.get("phase_chain"),
        "heartbeat_at": snapshot.get("heartbeat_at"),
    }
    return _append_task_error_entry(task_id, entry, episode=episode_key,
                                    codes=_STALL_ERROR_CODES)


# A13 观测接入（架构守护 BLOCKED#2 整改 2026-11-28）：stall / blocked 计数。
# 注册失败降级 None 不阻断主路径；模式对齐 takeover_window.py / stale_uid.py。
_stall_total = None
_blocked_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _stall_total = _PC(
        "grape_runtime_stall_total",
        "stalled tasks observed by the stall observability sweep",
        ["signal", "reason"], registry=_obs_public.prometheus_registry())
    _blocked_total = _PC(
        "grape_runtime_blocked_total",
        "blocking-terminal classifications by error kind",
        ["kind"], registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _stall_total = None
    _blocked_total = None
    try:
        from src.kernel import logging as _lg
    except Exception:
        import logging as _lg
    _lg.getLogger(__name__).warning(
        f"stall/blocked counters unavailable: {type(_e).__name__}: {_e}")


def _metrics_stall_inc(signal: str, reason: str) -> None:
    if _stall_total is not None:
        try:
            _stall_total.labels(signal=signal, reason=reason).inc()
        except Exception:
            pass


def _metrics_blocked_inc(kind: str) -> None:
    if _blocked_total is not None:
        try:
            _blocked_total.labels(kind=kind).inc()
        except Exception:
            pass


def sweep_stall_observability(now_epoch: Optional[float] = None,
                              cfg: Optional[Dict[str, Any]] = None) -> int:
    cfg = _config() if cfg is None else cfg
    if not stall_observe_enabled(cfg=cfg):
        return 0
    now = float(now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp())
    found = 0
    for task in _load_running_tasks():
        tid = str(task.get("id") or "")
        if not tid:
            continue
        # Issue #6924：等沙箱槽位不是静默停摆——退避重试占位/容量排队有效期内不判
        # STALL_DETECTED；占位过期后照常暴露，避免把 Timer 未兑现的异常永久掩盖。
        try:
            from src.domains.runtime.engine.sandbox_setup_retry import capacity_wait_reason
            _wait_reason = capacity_wait_reason(task)
        except Exception:  # noqa: BLE001 - 判定失败回落既有停摆观测
            _wait_reason = ""
        if _wait_reason:
            log.info(f"stall_observe: task {tid} waiting for sandbox capacity "
                     f"(queue_reason={_wait_reason}), skip stall judgement")
            continue
        threshold, src = stall_threshold_sec(task, cfg)
        # 观测基值：没有显式观测超时配置时取任务类型分档阈值（sre/iac 2400s），
        # 长耗时档的放大系数为 1，否则与调度侧判死口径分叉（sre 观测窗退回 600s 误报）。
        if src == "default":
            threshold, _ = tier_no_progress_threshold(task)
        messages = _load_task_messages(tid)
        snapshot = compute_progress_snapshot(
            task, messages, _runtime_for(task.get("runtime_id")), now_epoch=now)
        thr = effective_threshold(snapshot, threshold, task)
        stall = evaluate_stall(snapshot, threshold_sec=thr, now_epoch=now)
        if not stall.get("stalled"):
            _observe_blocked_error_stream(task, tid, messages)
            continue
        episode = (snapshot.get("effective_progress") or {}).get("last_at") or str(task.get("started_at") or "")
        episode_key = f"{tid}:{episode}"
        if not _append_stall_diagnostic(tid, snapshot, stall, episode_key):
            continue
        repo_key = str(task.get("repo_key") or "")
        issue_id = str(task.get("issue_id") or "")
        issue_number = issue_id.lstrip("#") if issue_id else 0
        _metrics_stall_inc(str(stall.get("signal") or ""), str(stall.get("stall_reason") or ""))
        _stage = str(task.get("agent_type") or task.get("skill") or "")
        _reason_label = STALL_REASON_LABELS.get(str(stall.get("reason") or ""), "")
        _minutes = round(float(stall.get("effective_silent_sec") or 0) / 60.0, 1)
        _retry_url = build_retry_url(task)
        text = build_stalled_notification_text(
            snapshot, stall, repo_key=repo_key, issue_number=issue_number,
            stage=_stage, reason=_reason_label)
        record_observability_timeline(
            repo_key=repo_key, issue_id=issue_id,
            agent_type=str(task.get("agent_type") or ""),
            event_type=EVENT_TYPE_STALLED,
            summary=(f"任务静默停摆：有效进展静默 {stall.get('effective_silent_sec')}s "
                     f">= {stall.get('threshold_sec')}s"),
            result=text,
            payload={"task_id": tid, "snapshot": snapshot, "stall": stall},
            idempotency_key=f"stalled:{episode_key}", status="running")
        dispatch_observability_notification(
            repo_key=repo_key, issue_number=issue_number,
            kind="runtime_stalled", text=text, discriminator=episode_key,
            stage=_stage, stalled_minutes=_minutes, reason=_reason_label,
            retry_url=_retry_url, event_url=_retry_url)
        found += 1
        log.warning(f"stall_observe: task {tid} stalled "
                    f"(effective_silent={stall.get('effective_silent_sec')}s, "
                    f"threshold={stall.get('threshold_sec')}s)")
    return found


def _observe_blocked_error_stream(task: Dict[str, Any], tid: str,
                                  messages: List[Dict[str, Any]]) -> None:
    repo_key = str(task.get("repo_key") or "")
    issue_id = str(task.get("issue_id") or "")
    if not repo_key:
        return
    reason = _latest_blocking_error(messages, task)
    if not reason:
        return
    issue_number = issue_id.lstrip("#") if issue_id else 0
    text = build_blocked_notification_text(
        reason, repo_key=repo_key, issue_number=issue_number)
    text = ("⚠️ 任务仍在运行但错误流已出现疑似阻塞原因（等待失败上报确认终态）：\n"
            + text)
    # QA 复评判断项：幂等键锚定 task+code+episode（本轮运行）而非错误消息时间戳，
    # 401/403 循环刷日志时同一轮只告警一次，避免通知风暴与旧错误反复回放。
    episode = f"{tid}:{reason.get('error_code')}:{task.get('started_at') or ''}"
    wrote = record_observability_timeline(
        repo_key=repo_key, issue_id=issue_id,
        agent_type=str(task.get("agent_type") or ""),
        event_type=EVENT_TYPE_BLOCKED,
        summary=(f"疑似阻塞（运行中）：{reason.get('error_code')} · "
                 f"{reason.get('message')}"),
        result=text,
        payload={"blocked_reason": reason, "task_id": tid, "task_status": "running",
                 "reason": str(reason.get("detail") or reason.get("message") or ""),
                 "detail": str(reason.get("detail") or "")},
        idempotency_key=f"blocked-hint:{episode}",
        status="running")
    if wrote and wrote > 0:
        dispatch_observability_notification(
            repo_key=repo_key, issue_number=issue_number,
            kind="runtime_blocked", text=text,
            discriminator=episode,
            stage=str(task.get("agent_type") or task.get("skill") or ""),
            reason=str(reason.get("message") or reason.get("kind") or ""),
            retry_url=build_retry_url(task), event_url=build_retry_url(task))
        log.warning(f"stall_observe: task {tid} blocking error in stream "
                    f"code={reason.get('error_code')} (still running, observe-only)")
