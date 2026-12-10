from __future__ import annotations

import re

TELEGRAM_TEXT_LIMIT = 3900
TELEGRAM_HARD_LIMIT = 4096
_FENCE = "```"

_IMAGE_RE = re.compile(r"!\[([^\]\n]*)\]\((\S+?)\)")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((\S+?)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*$")
_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"__([^_\n]+?)__")
_ITALIC_RE = re.compile(r"(?<![\w*])_([^_\n]+?)_(?![\w*])")
_STRIKE_RE = re.compile(r"~~([^~\n]+?)~~")

_TOKEN_RE = re.compile(r"\x00(\d+)\x00")


def _escape(text: str) -> str:
    text = re.sub(r"&(?!(?:amp|lt|gt|quot|#\d+);)", "&amp;", text)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _convert_segment(segment: str) -> str:
    tokens: list[str] = []

    def _stash(value: str) -> str:
        tokens.append(value)
        return f"\x00{len(tokens) - 1}\x00"

    segment = _INLINE_CODE_RE.sub(
        lambda m: _stash("<code>" + _escape(m.group(1)) + "</code>"), segment)
    segment = _IMAGE_RE.sub(
        lambda m: _stash(f'<a href="{_escape(m.group(2))}">'
                         f'{_escape(m.group(1)) or _escape(m.group(2))}</a>'), segment)
    segment = _LINK_RE.sub(
        lambda m: _stash(f'<a href="{_escape(m.group(2))}">'
                         f'{_escape(m.group(1))}</a>'), segment)
    segment = _escape(segment)
    # 3) 语法改写（结果占位，避免被后续规则二次命中）
    segment = _HEADING_RE.sub(lambda m: _stash("<b>" + m.group(1) + "</b>"), segment)
    segment = _BOLD_RE.sub(lambda m: _stash("<b>" + m.group(1) + "</b>"), segment)
    segment = _BOLD_UNDER_RE.sub(lambda m: _stash("<b>" + m.group(1) + "</b>"), segment)
    segment = _ITALIC_RE.sub(lambda m: _stash("<i>" + m.group(1) + "</i>"), segment)
    segment = _STRIKE_RE.sub(lambda m: _stash("<s>" + m.group(1) + "</s>"), segment)

    def _restore(match: re.Match) -> str:
        index = int(match.group(1))
        return tokens[index] if index < len(tokens) else ""

    return _TOKEN_RE.sub(_restore, segment)


def format_html(text: str) -> str:
    if not text:
        return ""
    parts = text.split(_FENCE)
    for i in range(0, len(parts), 2):
        parts[i] = _convert_segment(parts[i])
    for i in range(1, len(parts), 2):
        parts[i] = "<pre>" + _escape(parts[i]) + "</pre>"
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


def split_text(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    budget = limit - 8 if (_FENCE in text and limit > 16) else limit
    chunks = _char_chunks(text, budget)
    result: list[str] = []
    reopen = False
    for chunk in chunks:
        if reopen:
            chunk = _FENCE + "\n" + chunk
        if chunk.count(_FENCE) % 2 == 1:
            chunk = chunk + "\n" + _FENCE
            reopen = True
        else:
            reopen = False
        result.append(chunk)
    return result


def render_markdown(text: str) -> str:
    return format_html(text)


__all__ = [
    "TELEGRAM_HARD_LIMIT",
    "TELEGRAM_TEXT_LIMIT",
    "format_html",
    "render_markdown",
    "split_text",
]