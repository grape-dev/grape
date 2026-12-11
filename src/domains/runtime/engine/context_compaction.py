"""Context compaction for Agent sessions (Cordis context compaction pattern adapted for Grape).

When accumulated task messages exceed a threshold, generate a summary of older messages
and replace them, preventing LLM context window overflow and timeout.

This runs on the server side (in _execute_task's message reporting loop) and on the
hermes ACP side (checking state.db size before session/resume).
"""
import json
import logging
import os
import time
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # 仅供静态检查解析 `check_state_db_size()` 的字符串返回注解（运行期不导入）
    from src.domains.runtime.engine.state_db_maintenance import StateDbCheckResult

log = logging.getLogger("devops-bot")

# Threshold: trigger compaction when message count exceeds this
COMPACTION_THRESHOLD = int(os.environ.get("GRAPE_COMPACTION_THRESHOLD", "200"))
# Issue #6405：超长输入（>=64k tokens）即使消息条数不多也要截断/分片——条数阈值
# 对「少数超长消息」失效，会让长上下文退化（seq=198232 的 JSON 退化样本
# input≈71755 tokens）。CJK 1 字符 ≈ 1 token、ASCII 4 字符 ≈ 1 token 保守估算。
INPUT_TOKEN_BUDGET = int(os.environ.get("GRAPE_COMPACTION_TOKEN_BUDGET", "65536"))
_TOKEN_CHARS_PER_TOKEN = 4
# Keep this many recent messages after compaction
COMPACTION_KEEP_RECENT = int(os.environ.get("GRAPE_COMPACTION_KEEP_RECENT", "50"))
# 超预算时保留的最近消息下限（低于此值不再裁剪，避免把最近上下文清空）。
COMPACTION_MIN_RECENT = int(os.environ.get("GRAPE_COMPACTION_MIN_RECENT", "4"))
# Summary placeholder inserted before recent messages
_SUMMARY_MARKER = "[compacted-history]"


def _estimate_text_tokens(text: str) -> int:
    """保守估算单段文本的 token 数。

    ASCII 按 4 字符 ≈ 1 token；非 ASCII（中文等 CJK）按 1 字符 ≈ 1 token。
    只按字符数/4 会把以中文为主的长上下文低估数倍，导致 >=64k 的会话不触发截断。
    """
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return non_ascii + ascii_chars // _TOKEN_CHARS_PER_TOKEN


def estimate_tokens(messages: list[dict]) -> int:
    """近似估算消息 token 数（CJK 1 字符/token，ASCII 4 字符/token）。"""
    total = 0
    for msg in messages or []:
        data = msg.get("data", "") if isinstance(msg, dict) else msg
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        total += _estimate_text_tokens(text)
    return total


def should_compact(messages: list[dict]) -> bool:
    """触发压缩：消息条数超阈值 或 估算输入 token 超预算（>=64k）。"""
    return len(messages) > COMPACTION_THRESHOLD or estimate_tokens(messages) >= INPUT_TOKEN_BUDGET


def compact_messages(messages: list[dict]) -> list[dict]:
    """Compact older messages into a summary, keeping recent ones intact.

    Instead of calling an LLM (which would add latency and cost), we generate
    a structured summary of the old messages: count by type, extract key
    tool_use names, and truncate long text outputs. This is sufficient to
    reduce context size while preserving execution trace.

    Args:
        messages: Full list of task_messages dicts with 'type' and 'data'

    Returns:
        Compacted list: [summary_message, ...recent_messages]
    """
    if not should_compact(messages):
        return messages

    keep = COMPACTION_KEEP_RECENT
    # Issue #6405：条数未超阈值但 token 超预算时，进一步收缩保留窗口直到预算内
    # （截断/分片），不低于最近消息下限，避免把执行尾部上下文清空。
    while keep > COMPACTION_MIN_RECENT and estimate_tokens(messages[-keep:]) >= INPUT_TOKEN_BUDGET:
        keep -= 1
    keep = max(keep, min(COMPACTION_MIN_RECENT, len(messages)))

    old_messages = messages[:-keep]
    recent_messages = messages[-keep:]

    # Build structured summary
    type_counts: dict[str, int] = {}
    tool_names: list[str] = []
    text_snippets: list[str] = []

    for msg in old_messages:
        msg_type = msg.get("type", "unknown")
        type_counts[msg_type] = type_counts.get(msg_type, 0) + 1

        data = msg.get("data", "")
        if msg_type == "tool_use" and isinstance(data, dict):
            tool_names.append(data.get("tool", ""))
        elif msg_type == "text" and isinstance(data, str):
            # Keep first 80 chars of each text message as snippet
            if len(data.strip()) > 0:
                text_snippets.append(data.strip()[:80])

    summary_parts = [
        f"{_SUMMARY_MARKER} ({len(old_messages)} messages compacted)",
        f"Type counts: {json.dumps(type_counts, ensure_ascii=False)}",
    ]
    if tool_names:
        # Deduplicate tool names, keep order
        seen = set()
        unique_tools = [t for t in tool_names if t and not (t in seen or seen.add(t))]
        summary_parts.append(f"Tools used: {', '.join(unique_tools[:20])}")
    if text_snippets:
        summary_parts.append(f"Key text: {' | '.join(text_snippets[:10])}")

    summary_msg = {
        "type": "text",
        "data": "\n".join(summary_parts),
    }

    log.info(
        f"Context compaction: {len(old_messages)} old messages -> 1 summary, "
        f"keeping {len(recent_messages)} recent (total {len(old_messages) + len(recent_messages)} -> {len(recent_messages) + 1})"
    )

    return [summary_msg] + recent_messages


def check_state_db_size(hermes_home: str, threshold_mb: Optional[float] = None,
                        **kwargs) -> "StateDbCheckResult":
    """检测 hermes state.db 体积并在超阈值时执行就地清理（Issue #3773）。

    返回值是 ``state_db_maintenance.StateDbCheckResult``：``bool(result)`` 为 True
    表示需要放弃 resume（``skip_resume``），保留与历史调用方的布尔语义兼容。
    """
    from src.domains.runtime.engine.state_db_maintenance import (
        check_state_db_size as _check,
        max_bytes_default,
    )

    result = _check(hermes_home, threshold_mb=threshold_mb, **kwargs)
    if result.exceeded:
        size_mb = result.before_bytes / (1024 * 1024)
        limit_mb = (threshold_mb if threshold_mb is not None
                    else max_bytes_default() / (1024 * 1024))
        log.warning(
            f"state.db size {size_mb:.1f}MB exceeds threshold {limit_mb}MB, "
            f"cleanup={result.cleanup.result if result.cleanup else 'not_run'} "
            f"reason={result.reason or 'n/a'} skip_resume={result.skip_resume}"
        )
    return result
