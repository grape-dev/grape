from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine.skill_materialize import SKILL_REPULL_CAUSE

# 上游瞬时特征（小写匹配）。保守面：未命中任何特征 → 不重试。
# 独命中，要求与网络/流/鉴权上下文佐证，避免普通业务失败文本误分类为可重试。

TRANSIENT_PATTERNS = [
    r"connection\s*(reset|refused|closed|aborted|failed|failure|error|dropped)",
    r"econnreset|econnrefused|epipe",
    r"broken\s*pipe",
    r"socket\s*hang\s*up",
    # Issue #5068：上游模型流 / 传输层瞬时抖动（worker `task_start` 重试耗尽原文
    # `task_start failed after 3 retries (network error)` 此前不命中任何特征 →
    # 被判为永久失败并落 ProcessKilled）。仅匹配带网络语义的完整短语，避免
    # 业务文案里零散的 "error" 被误判。
    r"network\s*(error|failure|exception|unreachable|reset|timeout|timed\s*out|down)",
    r"task_start\s+failed\s+after\s+\d+\s+retr(?:y|ies)",
    r"upstream\s*(unavailable|disconnected|flush\s*error|timed?\s*out|timeout"
    r"|connection\s*(reset|refused|closed|failed|dropped))",
    # 传输层对象（request/response/upload/download）必须带瞬时动作限定词才命中，
    # 避免「upload failed: quota exceeded」「upstream error: invalid payload」等
    # 永久/业务失败被误判为可重试（Issue #5068 QA 审查）。
    r"(request|response|upload|download)[\s\S]{0,20}"
    r"(aborted|interrupted|terminated|timed?\s*out|timeout|reset|refused|disconnected)",
    r"\bstream\s*(error|aborted|closed|interrupted|terminated|flush\s*error|unexpectedly)",
    r"(connection|socket|stream|read|network|https?|pool)[\s\S]{0,40}(timeout|timed?\s*out)"
    r"|(timeout|timed?\s*out)[\s\S]{0,40}(connection|socket|stream|read|network|https?|pool)",
    r"(?:http|https|status[_\s]?code|response\s*(?:code)?|exit)[\s\S]{0,30}\b50[234]\b"
    r"|\b50[234]\b[\s\S]{0,30}(?:bad\s*gateway|service\s*unavailable|server\s*error)"
    r"|bad\s*gateway|service\s*unavailable|gateway\s*timeout",
    # 限流/过载：裸 overloaded/capacity 不单独命中（防业务文案误判）——要求服务端上下文
    r"rate\s*limit|too\s*many\s*requests"
    r"|(upstream|provider|model|engine|api)[\s\S]{0,30}overloaded"
    r"|server\s+overloaded[\s\S]{0,30}(retry|requests|unavailable|please)"
    r"|capacity\s*(exceeded|limit)",
    # 429 且无配额证据：限流/退避语义仍是瞬态（配额证据由
    # _QUOTA_CODE_MESSAGE_RE 先行判定，命中则不会走到这里）
    r"(?:http|https|status[_\s]?code|response\s*(?:code)?|error|exit(?:[_\s]?code)?|engine)"
    r"[\s\S]{0,30}\b429\b"
    r"|\b429\b[\s\S]{0,30}(?:slow\s*down|rate\s*limit|too\s*many\s*requests|throttl|retry)",
    r"temporarily\s*unavailable|please\s*retry|retryable",
    r"iam\s*(token|auth|service|error|fail|refresh)|token\s*refresh|认证中心|鉴权中心",
    # Issue #4888：沙箱平台限流/资源不足（130597 是 CubeMaster 实证资源码）。
    # 结构化沙箱资源分类在 fail_task 更早的 sandbox_resource 钩子已优先处理；这里补齐
    # 三重兜底，保证同一类错误在其它调用路径也能命中瞬时分派。
    r"(?:sandbox|云沙箱|cube(?:master)?|process\s*kill(?:ed)?)[\s\S]{0,60}throttl(?:e|ed|ing)"
    r"|throttl(?:e|ed|ing)[\s\S]{0,60}(?:sandbox|云沙箱|cube(?:master)?)"
    r"|no\s*more\s*resource|\b130597\b",
]
_TRANSIENT_RE = re.compile("|".join(TRANSIENT_PATTERNS), re.I)

# Issue #6741：hermes 网关断连是「turn 结果未知」而非任务失败。与通用 gateway timeout
# 区分。本处是断连签名与分类名的唯一来源：恢复触发（agents 层）与失败分类（engine 层）
# 都从这里取，任一侧不得再各写一份，否则改一处漏一处会让「能分类却不 probe」。
GATEWAY_DISCONNECTED = "gateway_disconnected"
_GATEWAY_DISCONNECT_RE = re.compile(
    r"gateway\s+disconnected|turn\s+outcome\s+is\s+unknown", re.I)
# 结构化判据：网关的断连原因写在 JSON-RPC error.data 里，现场载荷（Issue #6741 原文）
# 只有 ``{"details": "Gateway disconnected; turn outcome is unknown. ..."}``。
# 网关私有补充键：只有网关自身才产的键，判定与对外文案共用这一份清单。判定按键名认定
# 断连（``details``/``message``/``reason`` 是任何失败都可能携带的通用描述键，裸
# ``gateway`` 只是容器名，按键名直判会把无关错误也算成断连，这几类只按内容匹配签名）；
# 脱敏侧据此把私有键从对外文案里剔掉——``gateway_session_id`` 是原始会话 id，可据此对
# 该网关发起 ``session/resume``，随 ``data`` 整段外发即绕开 ``session_id`` 字段的掩码。
GATEWAY_PRIVATE_DATA_KEYS = ("gateway_name", "gateway_disconnected", "gateway_session_id")
#: 承载散文的载荷键（内容可能是断连签名）：判定与断连原因取数共用这一份清单。
GATEWAY_DATA_TEXT_KEYS = ("details", "message", "reason", "gateway")


def data_without_private_keys(data):
    """``error.data`` 进对外文案前剔掉网关私有键（容器逐层下探）。

    拍平文案会落 ``errors``（写进任务记录）并被 ``failure_info.message`` 取作失败主
    字段；``data`` 整段拼进去时 ``gateway_session_id`` 就随之外发，绕开 ``session_id``
    字段的掩码。只剔私有键，其余键原样保留，其它引擎的 ``data`` 文案不受影响。
    """
    if isinstance(data, dict):
        return {k: data_without_private_keys(v) for k, v in data.items()
                if k not in GATEWAY_PRIVATE_DATA_KEYS}
    if isinstance(data, (list, tuple)):
        return [data_without_private_keys(v) for v in data]
    return data


def _gateway_disconnect_in(data, depth: int = 0) -> bool:
    """结构化载荷判定：网关键名认定，散文键（含裸 ``gateway``）只认内容签名。

    散文键的值可能是嵌套对象（``{"gateway": {"details": ...}}``）；只下探一层，
    更深的载荷不当作断连证据。
    """
    if not isinstance(data, dict):
        return False
    if any(k in data for k in GATEWAY_PRIVATE_DATA_KEYS):
        return True
    for key in GATEWAY_DATA_TEXT_KEYS:
        val = data.get(key)
        if isinstance(val, str):
            if _GATEWAY_DISCONNECT_RE.search(val):
                return True
        elif isinstance(val, dict) and depth == 0 and _gateway_disconnect_in(val, 1):
            return True
    return False


def is_gateway_disconnect(text=None, data=None) -> bool:
    """网关断连判定唯一入口：结构化 error.data 优先，文案签名兜底。"""
    if _gateway_disconnect_in(data):
        return True
    return bool(_GATEWAY_DISCONNECT_RE.search(str(text or "")))


def frames_indicate_gateway_disconnect(error_frames) -> bool:
    """结构化归因帧里的断连分类：与文案签名同源的判定入口。

    收尾侧把断连事实写进 ``error_frames`` 的 ``error_class``（分类名），
    ``error_kind`` 只承载引擎行为码，此处仍一并兼容，避免既有帧来源被漏读；
    重派闸门读帧而不只读拍平文案，避免 300 字符预算裁掉 data 签名后误回落瞬时分类。
    """
    for frame in error_frames or []:
        if not isinstance(frame, dict):
            continue
        if GATEWAY_DISCONNECTED in (frame.get("error_kind"), frame.get("error_class")):
            return True
    return False

# Issue #5098：派发/认领期绑定引擎瞬时不可达（离线/心跳过期/后端降级）→ 可重试；
# 无对应标签能力 / scope 不匹配 / 引擎行缺失属配置性永久错误 → 不重试。
TRANSIENT = "upstream_transient"
INFRA = "infra_transient"
EMPTY_OUTPUT = "empty_output"
DISPATCH_UNREACHABLE = "dispatch_unreachable"
DISPATCH_PERMANENT = "dispatch_unreachable_permanent"
# ── Issue #3822 轨 C-1：同一 task 24h 内 Model not found ≥2 次 → 配置故障告警 ──
#: 累计计数载体（agent_tasks.errors 的结构化条目，同一 task 只保留一条）
AUTH_CONFIG = "auth_config"
CONFIG_ERROR = "config_error"
QUOTA_EXHAUSTED = "quota_exhausted"
TASK_FAILURE = "task_failure"
#: Issue #6695：绑定技能未物化且注册源重拉未落地——技能在注册源里、只是本轮工位
#: 没落下，换引擎或换 worker 重派会重新下发取包通道并重新物化，属派发途中的错误
#: 而非任务内容错误（注册源根本没有该技能才落 TASK_FAILURE 终态）。
#: 单一定义源在 skill_materialize（拒执行文案与归类必须同一个字符串，各写一份会静默漂移）。
SKILL_MATERIALIZE = SKILL_REPULL_CAUSE

MODEL_CONFIG_ALERT = "MODEL_CONFIG_ALERT"
#: 累计窗口（秒）：24h 内反复命中同一配置错位才算「配置故障」，跨窗重置
MODEL_CONFIG_ALERT_WINDOW_SEC = 24 * 3600
#: 升级阈值：第 2 次命中即升级（首次失败已由 #1986 判死，不再静默重试）
MODEL_CONFIG_ALERT_ESCALATE_AT = 2
#: 日志签名（Loki/值班可 `|= "[MODEL_CONFIG_ALERT]"` 检索，与 #1985 引擎离线熔断区分）
MODEL_CONFIG_ALERT_LOG_TAG = "[MODEL_CONFIG_ALERT]"

#: 自动重派白名单。gateway_disconnected 不在其中：resume 只在网关侧查会话，回
#: sessionId 而不报告上一 turn 的完成态，任务可能已经做完；重派等于把工作再发一遍，
#: 与网关原文 "do not resend the work" 相悖。该分类落 manual_intervention，
#: 由运维按 failure_info 的 session_id/resume_outcome 决定是否续做。
_RETRYABLE = (TRANSIENT, INFRA, EMPTY_OUTPUT, DISPATCH_UNREACHABLE,
              SKILL_MATERIALIZE)

#: 重派预算耗尽的记录码子集。终态摘要挑选记录与收敛文案判定「预算已耗尽」
#: 必须同源，各写一份字面量会在码表变更时静默漂移。
EXHAUSTED_ERROR_CODES = ("TRANSIENT_RETRY_EXHAUSTED",
                         "DISPATCH_TRANSIENT_RETRY_EXHAUSTED")

#: 失败摘要读取的 errors 记录码（fail_task / complete_task / direct_executor 共用
#: 单一事实源）。终态入口按此元组筛选分类记录，新增分类只改这里，避免双写漂移。
SUMMARY_ERROR_CODES = (*EXHAUSTED_ERROR_CODES, "TRANSIENT_RETRY",
                       "CONFIG_ERROR", "QUOTA_EXHAUSTED")


def resolve_failure_retry_record(errors) -> dict:
    _recs = [e for e in (errors or [])
             if isinstance(e, dict) and e.get("error_code") in SUMMARY_ERROR_CODES]
    if not _recs:
        return {}
    _ex = next((e for e in _recs
                if e.get("error_code") in EXHAUSTED_ERROR_CODES),
               _recs[-1])
    return {
        "error_class": _ex.get("error_class") or "",
        "attempts": _ex.get("attempts") or len(_recs),
        "max": _ex.get("max") or len(_recs),
        "reason": _ex.get("reason") or "",
        "error_code": _ex.get("error_code") or "",
        "exhausted": _ex.get("error_code") in EXHAUSTED_ERROR_CODES,
    }

_NON_TRANSIENT_RECORD_CODES = {
    AUTH_CONFIG: "TRANSIENT_RETRY",
    CONFIG_ERROR: "CONFIG_ERROR",
    QUOTA_EXHAUSTED: "QUOTA_EXHAUSTED",
}

# ── Issue #4966：模型配额耗尽（用户可行动错误，不可重试）──────────────
# 上游配额耗尽形态（实测）：429: {"message":"您当日免费模型Token额度已用完...","code":"42901"}
# 判定优先级置于瞬时特征之前——该文案可能同时含 "too many requests"/"retry" 等词，
# 若先命中 TRANSIENT 会被误判为网络抖动并自动重试。仅以 42901 / 额度 / quota 作为
# 配额证据；其余 429（如 "HTTP 429 slow down"）无配额语义，保留瞬态可重试策略。
_QUOTA_CODE_MESSAGE_RE = re.compile(
    r"\b42901\b"
    r"|insufficient[\s_-]*quota"
    r"|quota[\s_-]*(?:exhaust\w*|exceed\w*|used[\s_-]*up|limit)"
    r"|(?:额度|配额)[\s\S]{0,12}(?:用完|耗尽|不足|超限|已用尽)"
    r"|(?:用完|耗尽|不足|已用尽)[\s\S]{0,12}(?:额度|配额)",
    re.I)


def is_quota_exhausted_error(text: str) -> bool:
    return bool(_QUOTA_CODE_MESSAGE_RE.search(str(text or "")))


#: 明确的永久原因（校验失败 / 非法载荷 / 资源不存在 / 鉴权失败）——即便文案同时
#: 带传输层瞬时动作（如 ``request terminated: validation error``）也不得判为可重试。
#: 与传输层特征共用一条判定链，优先级置于瞬时特征之前（Issue #5068 QA 审查）。
_PERMANENT_CAUSE_RE = re.compile(
    r"validation\s*error|invalid\s*(?:payload|request|argument|parameter|input)"
    r"|\bnot\s*found\b|does\s+not\s+exist|no\s+such\s+(?:file|key|object)"
    r"|unauthorized|forbidden|permission\s*denied|access\s*denied"
    r"|syntax\s*error|type\s*error|assertion\s*error|missing\s+required",
    re.I)


# Issue #5068：结构化失败原因的建议动作口径（与 #4949 对齐，避免两链路分叉）。
# redispatch = 可重试，前端引导「重新派发」；manual_intervention = 永久错误/需人工介入。
ACTION_REDISPATCH = "redispatch"
ACTION_MANUAL = "manual_intervention"
_ACTION_LABELS = {
    ACTION_REDISPATCH: "可重新派发",
    ACTION_MANUAL: "需人工介入",
}


def is_retryable_error_class(error_class: str) -> bool:
    return (error_class or "") in _RETRYABLE


def failure_action(error_class: str) -> str:
    return ACTION_REDISPATCH if is_retryable_error_class(error_class) else ACTION_MANUAL


def failure_hints(error_class: str) -> dict:
    _action = failure_action(error_class)
    return {
        "retryable": _action == ACTION_REDISPATCH,
        "suggested_action": _action,
        "action_label": _ACTION_LABELS[_action],
    }


def classify_for_failure_info(exit_code, message: str) -> dict:
    _txt = str(message or "").strip()
    if not _txt:
        return {"error_class": "", "retryable": False, "suggested_action": ACTION_MANUAL}
    try:
        cls = classify_stream_failure(exit_code, _txt, has_output=True)
        out = {"error_class": cls["error_class"]}
        out.update(failure_hints(cls["error_class"]))
        return out
    except Exception:
        return {"error_class": "", "retryable": False, "suggested_action": ACTION_MANUAL}


def classify_stream_failure(exit_code, error_text: str, has_output: bool) -> dict:
    _txt = (error_text or "").strip()
    # 配置类错误优先（401/token 过期）——即便文本同时带 retry 字样也不盲目重试
    try:
        from src.kernel.token_service import is_auth_401_error
        if _txt and is_auth_401_error(_txt):
            return {"error_class": AUTH_CONFIG, "transient": False, "reason": _txt[:300],
                    "category": "config_error"}
    except Exception:
        pass
    # Issue #6695：技能物化失败的原因码优先于文本永久特征——拒执行文案含
    # "not materialized" 一类措辞，会被下面的 _PERMANENT_CAUSE_RE 误判成永久。
    if _txt and SKILL_MATERIALIZE in _txt:
        return {"error_class": SKILL_MATERIALIZE, "transient": True, "reason": _txt[:300],
                "category": "skill_materialize"}
    # Issue #3820：模型名不存在（404 + Model not found）→ config_error，不可重试
    if _txt:
        try:
            from src.domains.runtime.engine.engine_model import is_model_not_found_error
            if is_model_not_found_error(_txt):
                return {"error_class": CONFIG_ERROR, "transient": False, "reason": _txt[:300],
                        "category": "config_error"}
        except Exception as e:
            log.warning(f"transient_retry: model-not-found detection failed: {e}")
    # Issue #4966/#6009：配额耗尽优先于瞬时特征——429/42901/额度已用完不得进入重试链路
    try:
        from src.domains.runtime.engine.model_failure import classify_model_failure
        _mf = classify_model_failure(_txt, exit_code, has_output)
    except Exception as e:  # noqa: BLE001 - 分类失败回退既有文本判定
        log.warning(f"transient_retry: model failure classification failed: {e}")
        _mf = {"category": "unknown"}
    _category = _mf.get("category") or "unknown"
    if _txt and is_quota_exhausted_error(_txt):
        return {"error_class": QUOTA_EXHAUSTED, "transient": False, "reason": _txt[:300],
                "category": _category}
    # Issue #5068：明确的永久原因优先于传输层动作，避免 "request terminated:
    # validation error" 等被近邻动作误判为瞬时抖动。
    if _txt and _PERMANENT_CAUSE_RE.search(_txt):
        return {"error_class": TASK_FAILURE, "transient": False, "reason": _txt[:300],
                "category": _category}
    # Issue #6583：基础设施失败（sandbox_evict / SIGKILL / exit=-9 / OOM / 执行器不可达）
    # 归入可重试的 infra 层，走退避重派 + 告警，不在首跳直接终态 failed。
    # Issue #6009：配额与永久原因先于 infra 判定，带 infra 特征文本的配额/永久失败
    # 不得被误重试；infra 判定只在两者都不命中后生效。
    try:
        from src.domains.runtime.pipeline.dispatch_closure import (
            classify_dispatch_failure_layer, is_infra_failure)
        _layer = classify_dispatch_failure_layer(
            exit_code=exit_code, error_text=_txt, error_class="")
        if is_infra_failure(_layer):
            return {"error_class": INFRA, "transient": True,
                    "reason": (f"基础设施失败（{_layer.get('detail') or 'infra'}）："
                               f"{_txt[:240]}") if _txt else
                              f"基础设施失败（{_layer.get('detail') or 'infra'}，"
                              f"exit_code={exit_code}）",
                    "category": _category}
    except Exception as _le:
        log.warning(f"transient_retry: infra classification failed: {_le}")
    # Issue #6741：网关断连单独成类，便于 failure_info 与值班按签名聚合。transient
    # 是自动重派闸门：turn 结果未知时重发会把可能已完成的工作再做一遍，因此置 False，
    # 由 manual_intervention 交接（分类本身仍独立于 task_failure）。
    if _txt and is_gateway_disconnect(_txt):
        return {"error_class": GATEWAY_DISCONNECTED, "transient": False, "reason": _txt[:300],
                "category": _category}
    if _txt and _TRANSIENT_RE.search(_txt):
        return {"error_class": TRANSIENT, "transient": True, "reason": _txt[:300],
                "category": _category}
    # exit 0 但无可信产出（假完成硬门槛降级路径）→ 模型流静默中断
    if exit_code == 0 and not has_output:
        return {"error_class": EMPTY_OUTPUT, "transient": True,
                "reason": f"exit 0 with no verified output (exit_code={exit_code})",
                "category": _category}
    return {"error_class": TASK_FAILURE, "transient": False, "reason": _txt[:300],
            "category": _category}



_GIT_PUSH_RE = re.compile(
    r"(?:^|[;&|()\s`])(?:grape\s+)?git\s+push(?:\s|$)", re.I)
_REPOGIT_PUSH_RE = re.compile(r"\brepogit\b[\s\S]{0,40}\bpush\b", re.I)

_CMD_SEGMENT_RE = re.compile(r"&&|\|\||[;|&\n]")
_ECHO_SEGMENT_RE = re.compile(r"^\s*(?:echo|printf)\b", re.I)
_DRY_RUN_RE = re.compile(r"--dry-run\b", re.I)


def _has_push_evidence(cmd: str) -> bool:
    for seg in _CMD_SEGMENT_RE.split(cmd or ""):
        seg = seg.strip()
        if not seg or _ECHO_SEGMENT_RE.match(seg) or _DRY_RUN_RE.search(seg):
            continue
        if _GIT_PUSH_RE.search(seg) or _REPOGIT_PUSH_RE.search(seg):
            return True
    return False


def has_write_evidence(tool_uses, result_text: str) -> bool:
    if result_text:
        try:
            from src.domains.runtime.event_store import parse_agent_output_json
            _out = parse_agent_output_json(result_text)
            if _out and _out.get("actions") and _out.get("conclusion"):
                return True
        except Exception:
            pass
    try:
        from src.domains.runtime.event_store import _extract_tool_command
    except Exception:
        _extract_tool_command = None
    for _tu in (tool_uses or []):
        if not isinstance(_tu, dict):
            continue
        _cmd = ""
        if _extract_tool_command:
            try:
                _cmd = _extract_tool_command(_tu) or ""
            except Exception:
                _cmd = ""
        if not _cmd:
            _cmd = _tu.get("cmd", "") or ""
        _up = (_cmd or "").upper()
        if (("POST" in _up and any(k in _up for k in ("/COMMENTS", "/PULLS", "/MERGE_REQUESTS")))
                or ("A2A HANDOFF" in _up) or ("POST" in _up and "/API/A2A" in _up)):
            return True
        # Issue #2793：git push 纳入写证据口径（--dry-run 按子命令粒度排除，
        # echo/printf 打印文本不算）
        if _cmd and _has_push_evidence(_cmd):
            return True
    return False


def _collect_tool_uses_from_agent_logs(event_seq) -> list:
    if not event_seq:
        return []
    try:
        # Issue #4366：agent_logs 已拆进 append-only 子表，统一走带上限的读侧
        # （新表空回退旧列，灰度期两种落库形态都能回查到写操作证据）。
        from src.domains.runtime.event_store import get_agent_logs
        _logs, _truncated = get_agent_logs(event_seq)
        if not _logs:
            return []
        if _truncated:
            # 截断只影响早期日志；tool_use 证据通常落在最近窗口，仍按窗口内结果判定
            log.debug(f"transient_retry: agent_logs truncated for seq={event_seq}")
        _tus = []
        for _entry in _logs:
            if not isinstance(_entry, dict):
                continue
            if _entry.get("type") != "tool_use":
                continue
            _data = _entry.get("data")
            if isinstance(_data, dict):
                _tus.append(_data)
        return _tus
    except Exception as e:
        log.warning(f"transient_retry: collect tool_uses from agent_logs seq={event_seq} failed: {e}")
        return []


# ── R51 退避与上限（常量集中在 src/kernel/config.py，借鉴 PR #573 惯例）──

def retry_max() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX
        return GRAPE_TRANSIENT_RETRY_MAX
    except Exception:
        return 3


def retry_base_delay() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_BASE
        return GRAPE_TRANSIENT_RETRY_BASE
    except Exception:
        return 10


def retry_max_delay() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX_DELAY
        return GRAPE_TRANSIENT_RETRY_MAX_DELAY
    except Exception:
        return 300


def retry_budget() -> int:
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_BUDGET
        return GRAPE_TRANSIENT_RETRY_BUDGET
    except Exception:
        return 900


def _backoff_delay(attempts_before: int) -> int:
    return min(retry_base_delay() * (2 ** max(0, attempts_before)), retry_max_delay())


def _planned_retry_wait_budget(attempts_before: int, planned_delay: int = 0) -> int:
    total = max(0, planned_delay)
    for _i in range(max(0, attempts_before)):
        total += _backoff_delay(_i)
    return total


def _retry_budget_exhausted(attempts_before: int, planned_delay: int) -> bool:
    _budget = retry_budget()
    if _budget <= 0:
        return False
    return _planned_retry_wait_budget(attempts_before, planned_delay) > _budget



_CLASS_LABELS = {
    TRANSIENT: "上游瞬时抖动",
    INFRA: "基础设施中断（沙箱驱逐/信号终止/执行器不可达）",
    EMPTY_OUTPUT: "exit 0 空输出（模型流静默中断）",
    DISPATCH_UNREACHABLE: "派发期引擎瞬时不可达",
    GATEWAY_DISCONNECTED: "引擎网关断连（turn 结果未知，需按 session id 确认后续做）",
    DISPATCH_PERMANENT: "派发期引擎配置性不可用",
    AUTH_CONFIG: "配置类错误（鉴权/凭据）",
    CONFIG_ERROR: "模型配置错误（不可重试）",
    TASK_FAILURE: "任务执行失败",
}


def format_stream_failure_result(error_class: str, attempts: int, max_retries: int,
                                 reason: str = "", exit_code=None,
                                 errors=None, category: str = "",
                                 upstream_status=None, elapsed_ms=None,
                                 model: str = "") -> str:
    from src.domains.runtime.engine.model_failure import (
        CATEGORY_NETWORK, CATEGORY_QUOTA, CATEGORY_TIMEOUT, format_user_message)
    parts = []
    _label = _CLASS_LABELS.get(error_class, "模型流异常")
    _meta = ""
    if model:
        _meta += f"，模型 {model}"
    if upstream_status is not None:
        _meta += f"，上游响应码 {upstream_status}"
    if elapsed_ms is not None:
        try:
            _meta += f"，耗时 {int(elapsed_ms)}ms"
        except (TypeError, ValueError):
            pass
    if category in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
        parts.append(format_user_message(
            {"category": category, "upstream_status": upstream_status,
             "reason": reason},
            attempts=attempts, max_retries=max_retries,
            elapsed_ms=elapsed_ms, model=model))
    elif error_class == QUOTA_EXHAUSTED:
        # Issue #4966：可行动文案——不再输出「上游瞬时抖动（模型流异常）」
        parts.append(
            "当日模型配额已用尽：等待每日零点刷新额度，或在「自定义模型」配置自己的 "
            "API-Key 后继续使用（未自动重试）")
    elif error_class in (AUTH_CONFIG, CONFIG_ERROR):
        parts.append(f"{_label}，未自动重试")
    elif attempts:
        parts.append(f"上游瞬时抖动（{_label}），自动重试 {attempts}/{max_retries} 次后仍失败")
    else:
        parts.append(_label)
    if reason:
        parts.append(f"原因: {reason[:200]}")
    if exit_code is not None:
        parts.append(f"exit_code={exit_code}")
    if _meta and category not in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
        parts.append("失败上下文: " + _meta.lstrip("，"))
    _err_brief = "; ".join(str(e)[:160] for e in (errors or [])[:3])[:500]
    if _err_brief:
        parts.append(f"原始错误: {_err_brief}")
    # Issue #5068：结构化建议动作（与 failure_info.retryable/suggested_action 同口径）
    if is_retryable_error_class(error_class):
        parts.append("可重试：建议重新派发后再次执行")
    else:
        parts.append("不可重试：需人工介入（检查代码/凭据/模型配置）")
    return "❌ " + "；".join(parts)


def _notify_retry(task_id, attempt: int, max_retries: int, error_class: str, reason: str):
    try:
        from src.domains.runtime.engine.service import report_messages
        report_messages(task_id, [{
            "type": "task:retry",
            "data": f"上游瞬时抖动（{error_class}），正在自动重试（第 {attempt}/{max_retries} 次）；"
                    f"原因: {reason[:150]}",
        }])
    except Exception as _e:
        log.warning(f"transient_retry: task:retry notify failed for {task_id}: {_e}")


# ── R51/R53 重试执行 ─────────────────────────────────────────
#: agent_tasks.errors 保留槽位（transient_retry 与 no-progress 巡检共用同一口径）。

TASK_ERROR_SLOTS = 5

#: LINKED_WORKTREES_INJECT_FAILED 条目 reason 文本的存储截断长度（字符）。
# 五源：① 代码默认 ② 环境变量（未接入）③ 配置文件（未接入）④ CLI flag（未接入）⑤ 运行时覆盖（未接入）
# 影响面：agent_tasks.errors 中注入失败原因的单条长度上界，决定截断后是否还够排障归因。
# 回退路径：无 env 覆盖，改值须发版。
# <undecided: 需要 LINKED_WORKTREES_INJECT_FAILED 原因文本长度分布 P99 与排障实际
# 读取长度实测，才能把该值从 policy bound 收敛为实测上界；待决策项已在
# docs/issue-6583/pending-values.md 登记>
LINKED_WORKTREES_REASON_MAX_CHARS = 300


def parse_task_errors(raw) -> list:
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except Exception:
        return [str(raw)]
    if isinstance(v, list):
        return v
    return [str(v)]


def _pin_codes() -> set:
    codes = {MODEL_CONFIG_ALERT}
    try:
        from src.domains.runtime.handoff_guard import HANDOFF_CARRY_CODES

        codes.update(HANDOFF_CARRY_CODES)
    except Exception:  # noqa: BLE001 - 导入失败只影响保活，不阻断重试主流程
        pass
    return codes


def _prune_task_errors(entries, slots: int = TASK_ERROR_SLOTS) -> list:
    codes = _pin_codes()
    pinned = [e for e in entries
              if isinstance(e, dict) and e.get("error_code") in codes]
    rest = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") in codes)]
    budget = max(0, slots - len(pinned))
    return (rest[-budget:] if budget else []) + pinned


def _append_task_error(task_id, entry: dict):
    """把一条瞬态错误追加到任务的 errors 日志。"""
    with db_lock:
        c = db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        errs = parse_task_errors(row[0] if row else None)
        errs.append(entry)
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(_prune_task_errors(errs)), task_id))
        db.commit()


def record_linked_worktrees_inject_failed(task_id, repo_key, agent_type, reason,
                                          issue_number=""):
    """记录一条 LINKED_WORKTREES_INJECT_FAILED 错误条目。

    单一记录入口，避免 worker / direct 两处重复构造条目；结构化字段
    ``error_code/repo_key/agent_type/issue_number/reason`` 与 ERROR 日志同源。
    """
    try:
        if task_id:
            _append_task_error(task_id, {
                "error_code": "LINKED_WORKTREES_INJECT_FAILED",
                "repo_key": repo_key,
                "agent_type": agent_type,
                "issue_number": str(issue_number or ""),
                "reason": str(reason)[:LINKED_WORKTREES_REASON_MAX_CHARS]})
    except Exception as _le:
        log.warning(f"linked repos error record failed: {_le}")


def _is_model_config_alert(entry) -> bool:
    return isinstance(entry, dict) and entry.get("error_code") == MODEL_CONFIG_ALERT


def record_model_config_error(task_id, reason: str = "", error_class: str = CONFIG_ERROR) -> dict:
    out = {"count": 0, "escalated": False}
    if not task_id:
        return out
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return out
            entries = parse_task_errors(row[0])
            prior, kept = None, []
            for entry in entries:
                if _is_model_config_alert(entry):
                    prior = entry
                else:
                    kept.append(entry)
            count, first_seen = 1, now_iso
            escalated, escalated_at = False, ""
            if prior:
                fs = None
                try:
                    fs = datetime.fromisoformat(str(prior.get("first_seen_at") or ""))
                    if fs.tzinfo is None:
                        fs = fs.replace(tzinfo=timezone.utc)
                except Exception:
                    fs = None
                if fs and (now - fs).total_seconds() <= MODEL_CONFIG_ALERT_WINDOW_SEC:
                    count = int(prior.get("count") or 1) + 1
                    first_seen = prior.get("first_seen_at") or now_iso
                    escalated = bool(prior.get("escalated"))
                    escalated_at = str(prior.get("escalated_at") or "")
            newly_escalated = count >= MODEL_CONFIG_ALERT_ESCALATE_AT and not escalated
            if count >= MODEL_CONFIG_ALERT_ESCALATE_AT:
                escalated = True
                escalated_at = escalated_at or now_iso
            kept.append({
                "error_code": MODEL_CONFIG_ALERT,
                "error_class": error_class,
                "count": count,
                "first_seen_at": first_seen,
                "last_seen_at": now_iso,
                "escalated": escalated,
                "escalated_at": escalated_at,
                "window_sec": MODEL_CONFIG_ALERT_WINDOW_SEC,
                "reason": (reason or "")[:200],
            })
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_prune_task_errors(kept)), task_id))
            db.commit()
    except Exception as e:
        log.warning(f"transient_retry: record model config error failed for {task_id}: {e}")
        return out

    out = {"count": count, "escalated": escalated}
    if newly_escalated:
        log.error(
            f"{MODEL_CONFIG_ALERT_LOG_TAG} task {task_id} 24h 内第 {count} 次 Model not found"
            f" — 模型配置故障（非上游瞬时抖动，不重试）：引擎配置模型名与网关 /v1/models 不一致，"
            f"需运维核对模型清单/引擎默认模型；原因: {(reason or '')[:150]}")
    else:
        log.info(f"transient_retry: task {task_id} model config error #{count}"
                 f" (escalated={escalated})")
    return out


def _do_requeue(task_id, expected_started_at=None):
    from src.domains.runtime.engine.service import release_busy_slot
    # Issue #5273：回队写前显式终止旧实例并广播（收口 active 接管 + 登记 scratch 交接）。
    # 本函数由 worker 进程 Timer 调用（调用方即当前实例），故不吊销自身 worker tk_；
    # 跨实例单写者由回炉置 started_at=NULL（run_token 失效）兜底。
    from src.domains.runtime.engine.takeover import (
        EXPECT_NO_GENERATION, terminate_for_requeue_safe)
    # expected_started_at=None → 直调（既有测试）不校验；空串（快照时无代次）→ 要求当前仍无代次。
    _exp_gen = (None if expected_started_at is None
                else (expected_started_at or EXPECT_NO_GENERATION))
    terminate_for_requeue_safe(task_id, reason="transient_retry_requeue",
                               actor="transient_retry", revoke_worker=False,
                               expected_started_at=_exp_gen)
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, attempts, errors "
                      "FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                log.warning(f"transient_retry: task {task_id} vanished, skip requeue")
                return
            runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, attempts_hint, _prior_errors = row
            _archived = []
            _carried = []
            try:
                _pe = json.loads(_prior_errors) if _prior_errors else []
                if isinstance(_pe, list):
                    _pin = _pin_codes()
                    _carried = [e for e in _pe
                                if isinstance(e, dict) and e.get("error_code") in _pin]
                    _archived = [e for e in _pe if not (
                        isinstance(e, dict) and str(e.get("error_code", "")).startswith("TRANSIENT_RETRY"))
                        and not (isinstance(e, dict) and e.get("error_code") in _pin)]
            except Exception:
                pass
            # 归零 runtime_id 时回填 pool_tag/pool_agent_type（claim 兜底回收同款，
            # service.py L1046-1072 实测教训：归零后 pool_tag 为空 → 池匹配不命中、
            # 定向也失配 → 永久死任务）。空则取 agent_type，非空保持原值（回填 no-op）。
            _tag = pool_tag or (agent_type or "")
            _pool_agent_type = pool_agent_type or (agent_type or "")
            # Issue #3635：回炉到 queued 同步刷新 900s 硬窗口计时基线。
            from src.domains.runtime.engine.service import _queued_baseline_set_fragment
            _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
            # Issue #5273 QA 复审：UPDATE 与终止闸门同口径——只在执行代次未变时回炉，
            # 已被新 worker 重新 claim（started_at 改变）则不回炉、不误伤新执行。
            _where = "id=? AND status='running'"
            _tail: tuple = (task_id,)
            if expected_started_at is not None:
                _where += " AND COALESCE(started_at,'')=?"
                _tail = (task_id, str(expected_started_at or ""))
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "attempts=attempts+1, stream_ended=0, self_reported=0, "
                "exit_code=NULL, result_text='', pool_tag=?, pool_agent_type=?, created_at=?, "
                "errors=?"
                f"{_qbs_sql} "
                f"WHERE {_where}",
                (_tag, _pool_agent_type,
                 datetime.now(timezone.utc).isoformat(),
                 json.dumps(_carried + [{
                     "error_code": "TRANSIENT_RETRY",
                     "attempts": (attempts_hint or 0) + 1,
                     "retryable": True,
                     "suggested_action": ACTION_REDISPATCH,
                     "note": "prior-round errors archived to event agent_logs; "
                             "cleared to keep the 5-slot list from filling with "
                             "retry records and feeding stale transient keywords "
                             "back into classification; "
                             "MODEL_CONFIG_ALERT(counter) is carried over (#3822)"}]))
                + _qbs_param + _tail)
            ret = c.rowcount > 0
            if ret:
                if runtime_id:
                    try:
                        release_busy_slot(runtime_id, cursor=c)
                    except Exception as _e:
                        log.warning(f"transient_retry: release_busy_slot {runtime_id} failed: {_e}")
                # 事件同步回 pending + 重试提示（R53，用户可见）
                if event_seq:
                    try:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (f"上游瞬时抖动，正在自动重试（重试计数见任务 errors）", event_seq))
                    except Exception as _e:
                        log.warning(f"transient_retry: sync event pending failed {task_id}: {_e}")
            db.commit()
    except Exception as _exc:
        # Timer 线程内 DB 异常：不留静默卡 running——记录证据，僵尸回收兜底。
        # 不走 _append_task_error（它用同一把 db_lock，锁级故障时同样失败），
        # 直接裸 UPDATE + 新游标，最小依赖。
        log.warning(f"transient_retry: requeue DB error for task {task_id}: {_exc}", exc_info=True)
        try:
            _entry = json.dumps([{"error_code": "TRANSIENT_RETRY_SKIPPED",
                                  "reason": f"requeue transaction failed: {str(_exc)[:150]}"}])
            c2 = db.cursor()
            c2.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_entry, task_id))
            db.commit()
        except Exception as _pe:
            log.warning(f"transient_retry: skipped-retry record failed for {task_id}: {_pe}")
        return
    if ret:
        log.info(f"transient_retry: task {task_id} requeued for retry")
        if _archived:
            try:
                from src.domains.runtime.engine.service import report_messages
                report_messages(task_id, [{
                    "type": "log",
                    "data": "重试轮次归档（前轮诊断）: " + json.dumps(_archived, ensure_ascii=False)[:600],
                }])
            except Exception as _ae:
                log.warning(f"transient_retry: archive to agent_logs failed for {task_id}: {_ae}")
    else:
        # 降级记录（外部审查发现 1）：退避窗口内任务已被并发路径写终态
        # （人工取消/回收判死/停机标记）→ requeue 原子 no-op，但用户此前已看到
        # 「正在自动重试」提示。补一条可查证据：log + errors 追加。
        # 安全论据（对终态任务裸 UPDATE errors 列，此路径为新开先例，非既有模式）：
        # - _append_task_error 不经 update_task_status 终态幂等门（该门会拦终态
        #   任务的一切状态更新，但 errors 是纯记录字段，不迁移状态）；
        # - db_lock 内读改写 + [-5:] 截断，与 _append_task_error 既有结构一致；
        # - 不碰 events——update_event_complete 终态互斥无追加通道，且不绕过。
        try:
            with db_lock:
                _cur = db.cursor().execute(
                    "SELECT status, attempts FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            _final = (_cur[0] if _cur else "vanished") or "unknown"
            _sched_attempt = ((_cur[1] if _cur and len(_cur) > 1 else 0) or 0) + 1
            log.warning(f"transient_retry: requeue skipped for task {task_id} "
                        f"(terminal during backoff, status={_final})")
            _append_task_error(task_id, {
                "error_code": "TRANSIENT_RETRY_SKIPPED",
                "scheduled_attempt": _sched_attempt,
                "reason": f"scheduled retry attempt {_sched_attempt} did not run: task "
                          f"reached terminal state '{_final}' during backoff window"})
        except Exception as _e:
            log.warning(f"transient_retry: skipped-retry record failed for {task_id}: {_e}")


def retry_transient_task(task_id, exit_code, error_text: str, has_output: bool = False,
                          tool_uses=None, result_text: str = "",
                          delivery_out: dict | None = None,
                          error_frames=None) -> bool:
    if not task_id:
        return False
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status, attempts, errors, event_seq, started_at "
                            "FROM agent_tasks WHERE id=?",
                            (task_id,)).fetchone()
        if not row:
            return False
        status, attempts, _stored_errors, event_seq, _started_snap = row
        # Issue #4888：任务已被沙箱资源/容量路径回队时，迟到的失败上报视为「已处理」，
        # 由调用方跳过判死；不得再排一次重试（避免重复回队/代次漂移）。
        if status == "queued":
            log.info(f"transient_retry: task {task_id} already queued, treat as requeued")
            return True
        if status != "running":
            return False
    except Exception as e:
        log.warning(f"transient_retry: load task {task_id} failed: {e}")
        return False
    # 调用方未给错误文本时，用任务表已存 errors 兜底（worker 上报路径）。
    # 过滤本机制自身的 TRANSIENT_RETRY*/SKIPPED 记录：旧重试记录的 reason
    # 含瞬时特征词（如 "connection reset"），拼进兜底文本会把第二轮普通
    # 业务失败误分类为瞬时 → 盲重试到耗尽（外审 P1-1，已复现）。
    if not (error_text or "").strip() and _stored_errors:
        try:
            _se = json.loads(_stored_errors)
            if isinstance(_se, list):
                _se = [e for e in _se if not (
                    isinstance(e, dict) and str(e.get("error_code", "")).startswith("TRANSIENT_RETRY"))]
            error_text = " ".join(str(e) for e in _se) if isinstance(_se, list) else str(_se)
        except Exception:
            error_text = str(_stored_errors)

    _cls = classify_stream_failure(exit_code, error_text, has_output)
    # 结构化归因帧优先于文本签名：拍平文案受 300 字符预算截断，长 message 下网关
    # 断连签名（在 error.data 里）会被裁掉而回落成瞬时分类 → 自动重派与「turn 可能
    # 已完成、不要再发一遍」相悖。帧里的 error_class 是收尾侧同一判定的原始结论。
    if (frames_indicate_gateway_disconnect(error_frames)
            and _cls.get("error_class") != GATEWAY_DISCONNECTED):
        _cls = {"error_class": GATEWAY_DISCONNECTED, "transient": False,
                "reason": _cls.get("reason") or "",
                "category": _cls.get("category") or "unknown"}
    if not _cls["transient"]:
        # 非瞬时失败（auth_config/task_failure）：不重试，但把分类结果记进
        # errors——fail_task 终态摘要按 TRANSIENT_RETRY* 记录触发，配置类错误
        # 直接判死路径无记录会导致摘要回落原文（部署实测 D2 抓到）。
        # 仅 auth_config / config_error / quota_exhausted 记录（task_failure 是默认分类，记了是噪音）。
        # Issue #3820：config_error 用独立 error_code（不写 TRANSIENT_RETRY），
        # 失败摘要按该键取分类，记录中不出现 upstream_transient。
        # Issue #4966：quota_exhausted 同样独立记录，供 fail_task 生成可行动文案。
        if _cls["error_class"] in _NON_TRANSIENT_RECORD_CODES:
            _record_code = _NON_TRANSIENT_RECORD_CODES[_cls["error_class"]]
            try:
                _append_task_error(task_id, {
                    "error_code": _record_code,
                    "error_class": _cls["error_class"],
                    "reason": _cls["reason"][:200],
                    "note": "classified non-transient; not retried"})
            except Exception as e:
                log.warning(f"transient_retry: record config error failed for {task_id}: {e}")
            # Issue #3822：24h 内累积次数，≥2 次升级「配置故障」告警（日志签名 + 结构化计数）
            if _cls["error_class"] == CONFIG_ERROR:
                record_model_config_error(task_id, _cls["reason"])
        return False
    _effective_tool_uses = tool_uses
    if not _effective_tool_uses and event_seq:
        _effective_tool_uses = _collect_tool_uses_from_agent_logs(event_seq)
    if has_write_evidence(_effective_tool_uses, result_text):
        # 收尾瞬时故障降级（2026-11-16 #29 实测）：实质工作已产出且留痕（write
        # evidence），仅收尾动作（如发布评论）被上游瞬时 401/网络抖动打挂时，
        # 任务不应判 failed——审查结论与终态脱节会直接误导下游（#587 级联红色）。
        # 「不重试」≠「判死」：降级 completed + errors 留诊断（可追溯原始错误）。
        # 仅 has_output（有实质输出）才降级；纯崩溃空跑维持原 fail 路径。
        if has_output:
            # Issue #4440：瞬时降级为 completed 也是成功通道，不得绕过交付核实——
            # 写证据/结构化自述不是 PR 交付证据；核实未通过则不降级，交调用方判死
            # （failed + CODING_DELIVERY_UNVERIFIED 留痕）。
            from src.domains.runtime.engine.delivery_verify import (
                delivery_unverified_error_entry, is_delivery_unverified,
                verify_task_delivery)
            _dv = verify_task_delivery(task_id)
            if is_delivery_unverified(_dv):
                # 回传核实结果给调用方：统一落 exit_code=1 + 「Coding 未交付」前缀，
                # 避免调用方沿用原 exit_code 且事件 result 无原因。
                if delivery_out is not None:
                    delivery_out.update(_dv)
                try:
                    _append_task_error(task_id, delivery_unverified_error_entry(_dv))
                except Exception:
                    pass
                log.warning(f"transient_retry: task {task_id} transient degrade blocked "
                            f"by coding delivery verify (code={_dv.get('code')})")
                return False
            if _dv and _dv.get("pending_recheck"):
                # Issue #6813：查询超时不判失败，落结构化待复核记录供复核钩子消费。
                # Issue #6917：落库失败不能静默吞掉——记录丢失会让复核链断在这里，
                # 与 service/direct_executor 同伴一致留 WARNING 可追溯。
                from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
                try:
                    _append_task_error(task_id, pending_recheck_entry(_dv))
                except Exception as e:
                    log.warning(f"transient_retry: pending recheck record failed for "
                                f"{task_id}: {e}")
            _degrade_note = (f"收尾瞬时故障降级为完成：实质产出已留痕，收尾动作遇"
                             f"{_cls['error_class']}（{_cls['reason'][:150]}），未重试")
            try:
                _append_task_error(task_id, {
                    "error_code": "TRANSIENT_DEGRADED_COMPLETED",
                    "error_class": _cls["error_class"],
                    "reason": _cls["reason"][:200],
                    "note": "substantive work delivered (write evidence); tail-action "
                            "transient failure does not overturn it"})
            except Exception:
                pass
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute(
                        "UPDATE agent_tasks SET status='completed', exit_code=0, "
                        "result_text=COALESCE(NULLIF(result_text,''), ?), "
                        "stream_ended=1, completed_at=? "
                        "WHERE id=? AND status='running'",
                        (_degrade_note,
                         datetime.now(timezone.utc).isoformat(), task_id))
                    db.commit()
                log.info(f"transient_retry: task {task_id} {_cls['error_class']} with "
                         f"write evidence → degraded to completed (no retry)")
                return True
            except Exception as e:
                log.warning(f"transient_retry: degrade-to-completed failed for {task_id}: {e}")
                return False
        log.info(f"transient_retry: task {task_id} {_cls['error_class']} but has write "
                 f"evidence, no auto-retry")
        return False
    _attempts = attempts or 0
    _planned_delay = _backoff_delay(_attempts)
    _budget_exhausted = _retry_budget_exhausted(_attempts, _planned_delay)
    if _attempts >= retry_max() or _budget_exhausted:
        _hints = failure_hints(_cls["error_class"])
        _reason = _cls["reason"][:200]
        if _budget_exhausted and _attempts < retry_max():
            _reason = (f"retry budget exhausted ({retry_budget()}s) before attempt "
                       f"{_attempts + 1}; {_reason}")[:200]
        _append_task_error(task_id, {
            "error_code": "TRANSIENT_RETRY_EXHAUSTED",
            "attempts": _attempts, "max": retry_max(),
            "error_class": _cls["error_class"],
            "reason": _reason,
            "budget_exhausted": bool(_budget_exhausted),
            "budget_sec": retry_budget(),
            "max_delay_sec": retry_max_delay(),
            **_hints})
        log.info(f"transient_retry: task {task_id} retry exhausted "
                 f"(attempts={_attempts}, class={_cls['error_class']}, "
                 f"budget_exhausted={_budget_exhausted})")
        return False

    _append_task_error(task_id, {
        "error_code": "TRANSIENT_RETRY", "attempts": _attempts + 1,
        "max": retry_max(), "error_class": _cls["error_class"],
        "reason": _cls["reason"][:200],
        **failure_hints(_cls["error_class"])})
    _notify_retry(task_id, _attempts + 1, retry_max(),
                  _cls["error_class"], _cls["reason"])
    _delay = _planned_delay
    log.info(f"transient_retry: task {task_id} {(_cls['error_class'])} -> retry in {_delay}s "
             f"(attempt {_attempts + 1}/{retry_max()}, budget={retry_budget()}s)")
    # Issue #5273 QA 复审：捕获安排重试时的执行代次（started_at），Timer 触发后作为
    # 回炉闸门——若窗口内任务已被回炉并重新 claim 为新 running，不得误终止新执行。
    t = threading.Timer(_delay, _do_requeue, args=(task_id, _started_snap))
    t.daemon = True
    t.start()
    return True
