"""模型流瞬时异常自动重试（Issue #403，R50-R53）。

判定层收口：在任务终态收敛点（complete_task / fail_task / event_pipeline
direct 收尾）对失败原因分类，瞬时上游抖动（IAM 瞬断、模型流中断、exit 0
空输出）且无写操作副作用证据时，延迟 requeue 重跑而非直接判死。

设计约束（见 docs/weekly-08/model-stream-retry-design.md）：
- 复用 agent_tasks.attempts 列计数（无 schema 变更），上限默认 3；
- 指数退避经 threading.Timer，单次间隔上限由 GRAPE_TRANSIENT_RETRY_MAX_DELAY
  配置（默认 300s），远小于僵尸判死阈值（30min/6h）；
- 写操作证据闸门与假完成硬门槛共用同一证据定义（结构化产出 / tool_uses
  里的 POST comments|pulls / A2A handoff / git push），有证据一律不重试；
- 只拦截 running 状态任务（终态幂等先于本检查，由调用方保证）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

# ── R50 错误分类 ──────────────────────────────────────────────

# 上游瞬时特征（小写匹配）。保守面：未命中任何特征 → 不重试。
# 收窄原则（Issue #403 QA 审查 Suggestion）：裸 timeout/eof/iam 等高频词不单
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
    # 5xx：裸编号不单独命中（防 issue/PR 编号 502/503/504 误判）——要求 HTTP 上下文佐证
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

TRANSIENT = "upstream_transient"   # 上游瞬时抖动 → 可重试
EMPTY_OUTPUT = "empty_output"      # exit 0 空输出（假完成降级）→ 可重试
# Issue #5098：派发/认领期绑定引擎瞬时不可达（离线/心跳过期/后端降级）→ 可重试；
# 无对应标签能力 / scope 不匹配 / 引擎行缺失属配置性永久错误 → 不重试。
DISPATCH_UNREACHABLE = "dispatch_unreachable"
DISPATCH_PERMANENT = "dispatch_unreachable_permanent"
AUTH_CONFIG = "auth_config"        # VCS token/权限配置错误 → 不重试
CONFIG_ERROR = "config_error"      # 模型名不在网关可用列表（404 Model not found）→ 不重试
QUOTA_EXHAUSTED = "quota_exhausted"  # 模型配额耗尽（429 / code 42901 / 额度已用完）→ 不重试
TASK_FAILURE = "task_failure"      # 其余（默认业务失败）→ 不重试

# ── Issue #3822 轨 C-1：同一 task 24h 内 Model not found ≥2 次 → 配置故障告警 ──
#: 累计计数载体（agent_tasks.errors 的结构化条目，同一 task 只保留一条）
MODEL_CONFIG_ALERT = "MODEL_CONFIG_ALERT"
#: 累计窗口（秒）：24h 内反复命中同一配置错位才算「配置故障」，跨窗重置
MODEL_CONFIG_ALERT_WINDOW_SEC = 24 * 3600
#: 升级阈值：第 2 次命中即升级（首次失败已由 #1986 判死，不再静默重试）
MODEL_CONFIG_ALERT_ESCALATE_AT = 2
#: 日志签名（Loki/值班可 `|= "[MODEL_CONFIG_ALERT]"` 检索，与 #1985 引擎离线熔断区分）
MODEL_CONFIG_ALERT_LOG_TAG = "[MODEL_CONFIG_ALERT]"

_RETRYABLE = (TRANSIENT, EMPTY_OUTPUT, DISPATCH_UNREACHABLE)

#: 失败摘要读取的 errors 记录码（fail_task / complete_task / direct_executor 共用
#: 单一事实源）。终态入口按此元组筛选分类记录，新增分类只改这里，避免双写漂移。
SUMMARY_ERROR_CODES = ("TRANSIENT_RETRY_EXHAUSTED", "TRANSIENT_RETRY",
                       "DISPATCH_TRANSIENT_RETRY_EXHAUSTED",
                       "CONFIG_ERROR", "QUOTA_EXHAUSTED")


def resolve_failure_retry_record(errors) -> dict:
    """从任务 errors 记录择取失败分类（优先耗尽记录），供各终态入口单一复用。

    返回归一化结构 ``{"error_class","attempts","max","reason","error_code"}``；
    无分类记录返回 ``{}``（调用方按「无 #403 记录零变化」处理）。筛选口径唯一
    锚在 :data:`SUMMARY_ERROR_CODES`，新增分类只改该元组，杜绝终态入口双写漂移。
    """
    _recs = [e for e in (errors or [])
             if isinstance(e, dict) and e.get("error_code") in SUMMARY_ERROR_CODES]
    if not _recs:
        return {}
    _ex = next((e for e in _recs
                if e.get("error_code") in ("TRANSIENT_RETRY_EXHAUSTED",
                                           "DISPATCH_TRANSIENT_RETRY_EXHAUSTED")),
               _recs[-1])
    return {
        "error_class": _ex.get("error_class") or "",
        "attempts": _ex.get("attempts") or len(_recs),
        "max": _ex.get("max") or len(_recs),
        "reason": _ex.get("reason") or "",
        "error_code": _ex.get("error_code") or "",
    }

#: 需要写入 errors 的非瞬态分类 → error_code（task_failure 是默认分类，记了是噪音）。
#: error_code 为大写记录键（供失败摘要按 SUMMARY_ERROR_CODES 读取），与分类取值
#: （小写 error_class）不同；auth_config 沿用 TRANSIENT_RETRY 兼容既有摘要读取键。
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
    """Issue #4966：模型配额耗尽判定（42901 / 额度用完 / quota）。"""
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
    """分类是否属于可重试的上游瞬时抖动（供失败原因结构化复用）。"""
    return (error_class or "") in _RETRYABLE


def failure_action(error_class: str) -> str:
    """按分类给出建议动作（稳定机器键，前端据此做本地化文案）。"""
    return ACTION_REDISPATCH if is_retryable_error_class(error_class) else ACTION_MANUAL


def failure_hints(error_class: str) -> dict:
    """结构化失败原因补充字段：retryable / suggested_action / action_label。"""
    _action = failure_action(error_class)
    return {
        "retryable": _action == ACTION_REDISPATCH,
        "suggested_action": _action,
        "action_label": _ACTION_LABELS[_action],
    }


def classify_for_failure_info(exit_code, message: str) -> dict:
    """失败归因侧分类入口（不依赖 has_output，尽量给出可重试提示）。

    仅用于失败终态的展示/建议动作；真正是否重试仍由 retry_transient_task
    结合写操作证据与预算判定。
    """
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
    """R50：失败分类。返回 {error_class, transient, reason, category}。

    Issue #3820：404 `Model not found`（配置模型名不在网关 key 可用列表）是配置类错误，
    优先于瞬时特征判定——即便错误文案同时带 retry/retryable 字样也不得进入重试链路。

    Issue #6009：`category` 为面向用户的稳定三分类（额度/上游超时/流式网络中断），
    不改动既有 `error_class` 取值（下游重试/摘要口径保持兼容）。
    """
    _txt = (error_text or "").strip()
    # 配置类错误优先（401/token 过期）——即便文本同时带 retry 字样也不盲目重试
    try:
        from src.kernel.token_service import is_auth_401_error
        if _txt and is_auth_401_error(_txt):
            return {"error_class": AUTH_CONFIG, "transient": False, "reason": _txt[:300],
                    "category": "config_error"}
    except Exception:
        pass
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


# ── R52 副作用闸门（与假完成硬门槛共用证据定义）──────────────

# Issue #2793：git push 是不可逆的外部副作用（先 push 后收尾失败 = 实质产出已交付）。
# 识别原生 `git push`、`grape git push`（本仓推荐封装）以及 repogit 包装调用；
# `--dry-run` 不产生远端副作用，不算写证据。
_GIT_PUSH_RE = re.compile(
    r"(?:^|[;&|()\s`])(?:grape\s+)?git\s+push(?:\s|$)", re.I)
_REPOGIT_PUSH_RE = re.compile(r"\brepogit\b[\s\S]{0,40}\bpush\b", re.I)

# Issue #2793 审查修复：--dry-run 只豁免所在子命令，不得因
# `git push --dry-run a && git push origin b` 中第一条 dry-run 而丢失真实 push 证据；
# echo/printf 只是打印文本，不算执行过 push（收窄误报面）。
_CMD_SEGMENT_RE = re.compile(r"&&|\|\||[;|&\n]")
_ECHO_SEGMENT_RE = re.compile(r"^\s*(?:echo|printf)\b", re.I)
_DRY_RUN_RE = re.compile(r"--dry-run\b", re.I)


def _has_push_evidence(cmd: str) -> bool:
    """命令串中是否存在真实（非 --dry-run）的 git push / repogit push 子命令。

    按 shell 分隔符（&& / || / ; / | / & / 换行）拆分子命令后逐段判定：
    - 段内出现 `--dry-run` → 该段不算（dry-run 不产生远端副作用）；
    - 段以 echo/printf 开头 → 打印文本，不算执行 push；
    - 其余段命中 `git push` / `grape git push` / repogit 包装 → 算写证据。
    """
    for seg in _CMD_SEGMENT_RE.split(cmd or ""):
        seg = seg.strip()
        if not seg or _ECHO_SEGMENT_RE.match(seg) or _DRY_RUN_RE.search(seg):
            continue
        if _GIT_PUSH_RE.search(seg) or _REPOGIT_PUSH_RE.search(seg):
            return True
    return False


def has_write_evidence(tool_uses, result_text: str) -> bool:
    """任务失败前是否产生过外部写操作（评论/PR/A2A/git push）或结构化产出。

    有证据 → 重跑可能重复提交，一律不自动重试（留给人工）。
    Issue #2793：口径新增 `git push`（含 `grape git push` / repogit 包装调用；
    `--dry-run` 仅豁免其所在子命令，echo/printf 打印文本不算），与
    `POST /comments|/pulls|merge_requests`、A2A handoff 并列。
    """
    if result_text:
        try:
            from src.api.event_store import parse_agent_output_json
            _out = parse_agent_output_json(result_text)
            if _out and _out.get("actions") and _out.get("conclusion"):
                return True
        except Exception:
            pass
    # 复用 event_store._extract_tool_command（读 input.command），与假完成硬门槛
    # 共用同一套证据提取（R52「同一套证据检测」严格成立）。
    try:
        from src.api.event_store import _extract_tool_command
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
    """从 events.agent_logs 回查 tool_use 条目（worker 上报路径证据补全）。

    worker 上报路径（fail_task / complete_task）调用方无 tool_uses 变量，但
    worker 执行期间的 tool_use 消息已由 report_messages 落入 events.agent_logs。
    当调用方未传 tool_uses 且任务有 event_seq 时，回查该字段以补全写操作证据，
    防止已 POST 评论/PR/A2A 后的瞬时失败被自动重跑造成重复副作用。
    """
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
    """单次退避间隔上限（Issue #5068：可配置，默认 300s）。"""
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX_DELAY
        return GRAPE_TRANSIENT_RETRY_MAX_DELAY
    except Exception:
        return 300


def retry_budget() -> int:
    """累计退避总预算秒（Issue #5068：可配置；<=0 表示不限）。"""
    try:
        from src.kernel.config import GRAPE_TRANSIENT_RETRY_BUDGET
        return GRAPE_TRANSIENT_RETRY_BUDGET
    except Exception:
        return 900


def _backoff_delay(attempts_before: int) -> int:
    """指数退避：base × 2^attempts，封顶 retry_max_delay()。"""
    return min(retry_base_delay() * (2 ** max(0, attempts_before)), retry_max_delay())


def _planned_retry_wait_budget(attempts_before: int, planned_delay: int = 0) -> int:
    """截至本次重试的累计退避耗时（按指数序列计算，用于总预算判定）。"""
    total = max(0, planned_delay)
    for _i in range(max(0, attempts_before)):
        total += _backoff_delay(_i)
    return total


def _retry_budget_exhausted(attempts_before: int, planned_delay: int) -> bool:
    """总预算是否不足以支撑本次退避（预算 <=0 = 不限，仅受 MAX 次数约束）。"""
    _budget = retry_budget()
    if _budget <= 0:
        return False
    return _planned_retry_wait_budget(attempts_before, planned_delay) > _budget


# ── R53 分类失败摘要（借鉴 PR #573 format_stream_failure_result）──

_CLASS_LABELS = {
    TRANSIENT: "上游瞬时抖动",
    EMPTY_OUTPUT: "exit 0 空输出（模型流静默中断）",
    DISPATCH_UNREACHABLE: "派发期引擎瞬时不可达",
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
    """模型流最终失败 → 分类失败摘要（区分上游抖动 vs 配置错误）。

    供终态入口（fail_task / event_pipeline 收尾）写 result_text，用户侧
    可感知错误分类 + 重试次数 + 原始错误摘要（#403 验收第 2/4 条）。
    Issue #5068：摘要尾部追加可重试标识与建议动作，区分「可重新派发」与
    「需人工介入」（永久错误）。
    Issue #6009：``category`` 给定时按额度/上游超时/流式网络中断输出三类专属提示。
    """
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
    """R53：task:retry 事件透出（借鉴 PR #573）→ agent_logs/SSE 前端实时日志面板。

    走 report_messages 既有通道（task_messages 落库 + events.agent_logs 追加 +
    SSE fanout），前端 ↻ 橙色图标渲染。
    """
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


def parse_task_errors(raw) -> list:
    """agent_tasks.errors → list（坏 JSON/非列表回退为单元素列表，空值回退空列表）。"""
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
    """errors 裁剪窗口必须保留的条目码：模型配置计数 + 交接计数/续跑标记。"""
    codes = {MODEL_CONFIG_ALERT}
    try:
        from src.domains.runtime.handoff_guard import HANDOFF_CARRY_CODES

        codes.update(HANDOFF_CARRY_CODES)
    except Exception:  # noqa: BLE001 - 导入失败只影响保活，不阻断重试主流程
        pass
    return codes


def _prune_task_errors(entries, slots: int = TASK_ERROR_SLOTS) -> list:
    """裁剪 errors 到 slots 条，但 pin 住的条目（模型配置/交接）永不挤出。"""
    codes = _pin_codes()
    pinned = [e for e in entries
              if isinstance(e, dict) and e.get("error_code") in codes]
    rest = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") in codes)]
    budget = max(0, slots - len(pinned))
    return (rest[-budget:] if budget else []) + pinned


def _append_task_error(task_id, entry: dict):
    """R53：agent_tasks.errors 追加结构化条目（保留最近 TASK_ERROR_SLOTS 条）。"""
    with db_lock:
        c = db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        errs = parse_task_errors(row[0] if row else None)
        errs.append(entry)
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (json.dumps(_prune_task_errors(errs)), task_id))
        db.commit()


def _is_model_config_alert(entry) -> bool:
    return isinstance(entry, dict) and entry.get("error_code") == MODEL_CONFIG_ALERT


def record_model_config_error(task_id, reason: str = "", error_class: str = CONFIG_ERROR) -> dict:
    """累计同一 task 24h 内「模型配置错误」命中次数，≥2 次升级为「配置故障」告警。

    背景（Issue #3822）：生产 24h 内 125 次真实 `Model not found`、39 个任务、35 个 issue，
    同一任务被反复重试放大 3 倍，错误以 `upstream_transient` 呈现，值班按「上游抖动」放行。
    #1986 只做到「首次失败即判死」，**没有累积语义**——同一配置错位在不同轮次/重派里反复命中时
    依然只剩一条孤立的失败记录，监控面看不到「这是配置故障，不是抖动」。

    计数载体是 `agent_tasks.errors` 里的**唯一条** `MODEL_CONFIG_ALERT` 条目：
      {error_code, error_class, count, first_seen_at, last_seen_at, escalated, escalated_at,
       window_sec, reason}
    跨窗口（>24h）重置为 1；`_do_requeue` 复位 errors 时显式保留该条目（跨轮次累计不丢）。

    升级动作：
      - 首次跨过阈值写 `escalated=true` 并 `log.error` 固定签名 `[MODEL_CONFIG_ALERT]`
        （Loki 可直接检索；与 #1985 引擎永久离线熔断区分——本条是配置错位反复命中）；
      - 后续命中只更新 count/last_seen_at（不重复刷 error 日志）。

    返回 ``{"count": int, "escalated": bool}``；任务不存在/DB 故障时返回 `count=0` 且不抛错
    （累计失败不得阻断主失败路径）。
    """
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
                    prior = entry          # 只保留最后一条，历史重复条目丢弃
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
    """R51：重置回 queued（含信号/产出字段复位，防 cleanup 双信号判死误收）。

    与 requeue_task 的差异：requeue_task 不复位 stream_ended/self_reported/
    exit_code/result_text（面向客户端冲突回滚）；本函数面向整轮重跑。
    运行在 Timer 线程（外审 P1）：主事务体全程 try/except——任何 DB 异常
    记录 TRANSIENT_RETRY_SKIPPED 证据后由既有僵尸回收兜底（30min 引擎离线/
    6h 绝对上限），不留静默卡 running。
    """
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
            # 归档旧 errors 到事件侧 agent_logs（第 9 轮外审：note 声称 archived 但无实现）——
            # 旧诊断（NO_TOKEN/COMMENT_POST_FAILED 等）不随 5 槽清空丢失，任务详情外仍可查
            _archived = []
            _carried = []          # 累计计数/交接标记条目跨轮次保留（不归档、不清空）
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
                     "attempt": (attempts_hint or 0) + 1,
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
        # 归档：旧诊断落事件侧 agent_logs（report_messages 真实链路，任务详情外可查）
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
                          delivery_out: dict | None = None) -> bool:
    """判定层收口入口：可重试则安排退避 requeue 并返回 True。

    调用契约：仅在任务仍为 running、且调用方终态幂等检查之后调用
    （失败终态写入之前）。
    """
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
    # R52 副作用闸门：调用方未传 tool_uses 且有 event_seq 时，回查 agent_logs
    # 补全写操作证据（worker 上报路径：tool_use 已由 report_messages 落库）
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
                return True  # 调用方语义：已处理，跳过终态写入（终态已在此写为 completed）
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
        # R53：耗尽 → 记录诊断（分类 + 次数 + 摘要），交由调用方判死。
        # Issue #5068：补充 retryable / suggested_action，预算耗尽单独标记，
        # 前端据此区分「可重新派发」与「需人工介入」。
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
        "error_code": "TRANSIENT_RETRY", "attempt": _attempts + 1,
        "max": retry_max(), "error_class": _cls["error_class"],
        "reason": _cls["reason"][:200],
        **failure_hints(_cls["error_class"])})
    # R53：task:retry 实时透出（agent_logs/SSE → 前端 ↻ 图标）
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
