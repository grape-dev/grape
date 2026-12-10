from __future__ import annotations

import re

SLACK_TEXT_LIMIT = 38000
_FENCE = "```"

# 链接/图片：先摘出来（占位），避免转义与后续正则破坏 URL
_IMAGE_RE = re.compile(r"!\[([^\]\n]*)\]\((\S+?)\)")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((\S+?)\)")
# 已是 mrkdwn 的链接/图片（<url|文字>）：二次转换时原样保留，保证幂等
_MRKDWN_LINK_RE = re.compile(r"<([^|>\s]+)\|([^>\n]+)>")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*$")
_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"__([^_\n]+?)__")
_STRIKE_RE = re.compile(r"~~([^~\n]+?)~~")

_TOKEN_RE = re.compile(r"\x00(\d+)\x00")


def _escape(text: str) -> str:
    text = re.sub(r"&(?!(?:amp|lt|gt);)", "&amp;", text)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _convert_segment(segment: str) -> str:
    tokens: list[str] = []

    def _stash(value: str) -> str:
        tokens.append(value)
        return f"\x00{len(tokens) - 1}\x00"

    # 1) 原样保留：行内代码 / 图片 / 链接（链接内部 label 需要转义，URL 不转义）
    segment = _INLINE_CODE_RE.sub(lambda m: _stash("`" + m.group(1) + "`"), segment)
    segment = _IMAGE_RE.sub(
        lambda m: _stash(f"<{m.group(2)}|{_escape(m.group(1)) or m.group(2)}>"), segment)
    segment = _LINK_RE.sub(
        lambda m: _stash(f"<{m.group(2)}|{_escape(m.group(1))}>"), segment)
    segment = _MRKDWN_LINK_RE.sub(lambda m: _stash(m.group(0)), segment)
    segment = _escape(segment)
    # 3) 语法改写（结果同样占位，避免被后续斜体正则二次命中）
    segment = _HEADING_RE.sub(lambda m: _stash("*" + m.group(1) + "*"), segment)
    segment = _BOLD_RE.sub(lambda m: _stash("*" + m.group(1) + "*"), segment)
    segment = _BOLD_UNDER_RE.sub(lambda m: _stash("*" + m.group(1) + "*"), segment)
    segment = _STRIKE_RE.sub(lambda m: _stash("~" + m.group(1) + "~"), segment)

    def _restore(match: re.Match) -> str:
        index = int(match.group(1))
        return tokens[index] if index < len(tokens) else ""

    return _TOKEN_RE.sub(_restore, segment)


def format_mrkdwn(text: str) -> str:
    if not text:
        return ""
    parts = text.split(_FENCE)
    for i in range(0, len(parts), 2):
        parts[i] = _convert_segment(parts[i])
    return _FENCE.join(parts)


def _char_chunks(src: str, limit: int) -> list[str]:
    lines = src.splitlines(keepends=True)
    out: list[str] = []
    buf = ""
    for line in lines:
        while len(line) > limit:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:limit])
            line = line[limit:]
        if buf and len(buf) + len(line) > limit:
            out.append(buf)
            buf = ""
        buf += line
    if buf:
        out.append(buf)
    return out


def _fence_count(chunk: str) -> int:
    return chunk.count(_FENCE)


def split_text(text: str, limit: int = SLACK_TEXT_LIMIT) -> list[str]:
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    # 围栏续接需要额外 "```\n" 前缀 / "\n```" 后缀（各 4 字符）：先预留预算，
    # 保证补围栏后每块仍 ≤limit（否则只能截断，会丢内容）。
    budget = limit - 8 if (_FENCE in text and limit > 16) else limit
    chunks = _char_chunks(text, budget)
    result: list[str] = []
    reopen = False
    for chunk in chunks:
        if reopen:
            chunk = _FENCE + "\n" + chunk
        if _fence_count(chunk) % 2 == 1:
            chunk = chunk + "\n" + _FENCE
            reopen = True
        else:
            reopen = False
        result.append(chunk)
    return result


def render_markdown(text: str) -> str:
    return format_mrkdwn(text)


__all__ = [
    "SLACK_TEXT_LIMIT",
    "format_mrkdwn",
    "render_markdown",
    "split_text",
]
