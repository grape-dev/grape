"""把 coding 失败事件归因为「未调用 tasks complete 收尾」。

按 ``task_id`` 统计 ``task_messages``（缺失时回退 ``grape_t_event_agent_logs`` 子表与
旧列 ``events.agent_logs``）中 ``tasks complete`` 的调用次数：退出码非 0 且次数为 0 时，把 ``failure_info`` 的 ``error_type`` 改为
``MissingTasksComplete``，附最后一条 agent 消息摘要，并把原始 ``error_type``/``message``
保留为 ``upstream_error_type``/``upstream_message``，供需要真实死因的消费方读取。

只对 coding 事件生效。消息为空时不判定——缺少证据的失败不能断言没调收尾。
"""
from __future__ import annotations

import json
import logging
import re

from src.domains.runtime.agents.failure_info import (
    ERROR_KIND_MISSING_TASKS_COMPLETE)

_log = logging.getLogger("devops-bot")

MISSING_TASKS_COMPLETE = "MissingTasksComplete"
# 只认实际调用 ``grape tasks complete``：命令必须从 shell 分段起点（可带包装/环境变量）
# 开始，正文、grep/echo 引用的同名字串不算一次收尾。包装覆盖 ``nohup``、
# ``bash -c '<cmd>'`` 等外层 shell，内层命令仍需从起点开始。
_SHELL_WRAPPER = (
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+"          # FOO=bar
    r"|sudo|env|time|nohup"                    # wrapper commands
    r"|timeout\s+\S+"                          # timeout 300
    r"|(?:/bin/)?(?:bash|sh|zsh)\s+-[A-Za-z]*c\s+['\"]?"  # bash -c '<cmd>'
    r")\s*"
)
_TASKS_COMPLETE_RE = re.compile(
    r"(?:^|[;&|(\n]\s*)"
    + rf"(?:{_SHELL_WRAPPER})*"
    + r"(?:[\w./-]*/)?grape\s+tasks\s+complete\b",
    re.IGNORECASE,
)
# 其它 agent 的收尾约定不同，不在此模块检查。
_CHECK_AGENT_TYPES = ("coding",)
# 单条摘要上限：与 failure_info.message 同量级，避免整段对话正文落库。
_MAX_SUMMARY = 800


def _decode(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _clip(text: str, limit: int = _MAX_SUMMARY) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _embedded_command(text) -> str:
    """从 direct 路径旧列 ``msg``（``data`` 的文本渲染）里取出 command。

    ``msg`` 可能是 JSON、Python dict repr 或自然语言；只认定位到 ``command``
    键的值，避免把叙述文本里顺带提到的同名字串当成一次调用。
    """
    value = str(text or "").strip()
    if not value:
        return ""
    try:
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            cmd = (_decode(parsed.get("input")).get("command")
                   or parsed.get("command"))
            if cmd:
                return str(cmd).strip()
    except (TypeError, ValueError):
        _log.debug("command_of: JSON parse failed for value, falling back to regex")
    match = re.search(r"['\"]command['\"]\s*:\s*(['\"])(.*?)\1", value, re.DOTALL)
    return match.group(2).strip() if match else ""


def _command_of(entry) -> str:
    """从 task_message / agent_log 条目只取工具调用的 command（不取叙述文本）。

    兼容三种落库形态：DB 原始行（``input_json`` 为 JSON 字符串）、``report_messages``
    的日志条目（``data`` 为 ``{tool, input}``）、已解析的 ``input`` dict，以及
    direct 路径旧列 ``{time, type, msg}``（从 ``msg`` 文本里取 command）。只认
    command 字段，避免把消息正文里顺带提到的 ``tasks complete`` 误计为一次调用。
    """
    if not isinstance(entry, dict):
        return ""
    candidates = []
    data = entry.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("command"))
        candidates.append(_decode(data.get("input")).get("command"))
    candidates.append(_decode(entry.get("input")).get("command"))
    if entry.get("input_json"):
        candidates.append(_decode(entry.get("input_json")).get("command"))
    candidates.append(_embedded_command(entry.get("msg")))
    for value in candidates:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _content_of(entry) -> str:
    if not isinstance(entry, dict):
        return str(entry or "")
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        return content
    msg = entry.get("msg")
    if isinstance(msg, str) and msg.strip():
        return msg
    data = entry.get("data")
    if isinstance(data, dict):
        for key in ("text", "content"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
    elif isinstance(data, str) and data.strip():
        return data
    return ""


def _is_complete_call(text) -> bool:
    return bool(_TASKS_COMPLETE_RE.search(str(text or "")))


def count_tasks_complete_calls(messages) -> int:
    """统计条目中 ``grape tasks complete`` 收尾调用次数（按工具调用条目计一次）。"""
    count = 0
    for entry in (messages or []):
        if _is_complete_call(_command_of(entry)):
            count += 1
            continue
        entry_type = str(entry.get("type") or "").lower() if isinstance(entry, dict) else ""
        # 结构化工具的 command 可能被包在未识别的字段里，退回整条正文再判一次。
        if entry_type in ("tool_use", "tool_call") and _is_complete_call(_content_of(entry)):
            count += 1
    return count


def _from_agent(entry) -> bool:
    return str(entry.get("actor") or "agent").lower() in ("agent", "")


def last_agent_message(messages) -> str:
    """最后一条 agent 文本消息；无文本类型时退到任一 agent 非空正文，找不到返回空串。

    只看 ``actor=agent`` 的条目：takeover/用户写入的正文属于对话方，不是 agent 结论。
    """
    entries = [e for e in (messages or []) if isinstance(e, dict) and _from_agent(e)]
    for entry in reversed(entries):
        if str(entry.get("type") or "").lower() == "text":
            text = _clip(_content_of(entry))
            if text:
                return text
    for entry in reversed(entries):
        text = _clip(_content_of(entry))
        if text:
            return text
    return ""


def _is_failure_exit(exit_code) -> bool:
    try:
        return int(exit_code) != 0
    except (TypeError, ValueError):
        return False


def _is_delivery_root_cause(info) -> bool:
    """失败是否已由交付核验定性（结构化错误码优先，交付结论文案兜底）。

    交付核验失败的路由会写 ``error_code`` 并把「Coding 未交付/交付未核验」结论
    放进 message；若结构化码在收尾重建时未带过来，仍需凭结论文案识别，避免
    把已定性的交付根因误改成 MissingTasksComplete。
    """
    if not isinstance(info, dict):
        return False
    try:
        from src.domains.runtime.engine.delivery_verify import (
            DELIVERY_NOT_DELIVERED_PREFIX, DELIVERY_QUERY_TIMEOUT_MARKER,
            DELIVERY_ROOT_CAUSE_ERROR_CODES)
    except Exception:  # noqa: BLE001 - 归因降级：导入失败退回保守判定
        return False
    if str(info.get("error_code") or "") in DELIVERY_ROOT_CAUSE_ERROR_CODES:
        return True
    text = " ".join(str(info.get(k) or "") for k in
                    ("message", "upstream_message", "reason"))
    return (DELIVERY_NOT_DELIVERED_PREFIX in text
            or DELIVERY_QUERY_TIMEOUT_MARKER in text
            or "交付未核验" in text)


def apply_missing_tasks_complete(info, *, messages, exit_code, agent_type) -> dict:
    """对 coding 失败事件应用「缺 tasks complete」归因；不命中时原样返回。

    非 0 退出且 0 次收尾调用时，``error_type`` 改为 ``MissingTasksComplete``，
    ``message`` 取最后一条 agent 消息摘要；原始 ``error_type`` / ``message`` 分别
    保留在 ``upstream_error_type`` / ``upstream_message``，``exit_code`` 不动，
    向后兼容旧消费方。
    """
    if not info:
        return info
    if str(info.get("error_type") or "") == MISSING_TASKS_COMPLETE:
        return info
    # 交付核验已给出根因时不得再叠加 MissingTasksComplete：error_type 唯一指向根因，
    # 否则同一失败被标成两种死因、下游按 error_type 分型失真。
    if _is_delivery_root_cause(info):
        return info
    if str(agent_type or "").lower() not in _CHECK_AGENT_TYPES:
        return info
    if not _is_failure_exit(exit_code):
        return info
    if not messages:
        return info
    if count_tasks_complete_calls(messages) > 0:
        return info
    summary = last_agent_message(messages)
    original_type = str(info.get("error_type") or "")
    original_message = str(info.get("message") or "")
    enriched = dict(info)
    enriched["error_type"] = MISSING_TASKS_COMPLETE
    # Issue #6745：与挂起 / 进程退出并行的机器可读三态之一，下游按 error_kind 归因。
    enriched["error_kind"] = ERROR_KIND_MISSING_TASKS_COMPLETE
    enriched["task_complete_calls"] = 0
    if summary:
        enriched["last_agent_message"] = summary
        enriched["message"] = summary
    if original_type and original_type != MISSING_TASKS_COMPLETE \
            and not str(enriched.get("upstream_error_type") or "").strip():
        enriched["upstream_error_type"] = original_type
    if original_message and original_message != enriched.get("message"):
        enriched["upstream_message"] = original_message
    return enriched


def annotate_result(result: str, info) -> str:
    """事件 result 透出归因，下游无需翻日志即可判定；未命中归因时原样返回。"""
    if not info or str(info.get("error_type") or "") != MISSING_TASKS_COMPLETE:
        return result
    if MISSING_TASKS_COMPLETE in str(result or ""):
        return result
    label = info.get("phase_label") or info.get("phase") or ""
    head = f"[{MISSING_TASKS_COMPLETE}/{label}] 未调用 tasks complete 收尾"
    summary = str(info.get("last_agent_message") or "")
    tail = str(result or "").strip()
    # result 可能已由失败兜底写入同一摘要，再拼一次会重复正文。
    if summary and summary not in tail:
        head = f"{head}：{summary}"
    return f"{head}｜{tail}" if tail else head
