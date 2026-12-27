import re

DEFAULT_SUMMARY_CHARS = 8000

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+\S")


def _fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.strip()
    return (len(stripped) >= fence_len and stripped
            and set(stripped) == {fence_char})


def _markdown_cut_offset(content: str, limit: int) -> int:
    best = 0
    fence_char = ""
    fence_len = 0
    pending_paragraph_end = 0
    offset = 0
    for raw_line in content.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        line_end = offset + len(line)
        if fence_char:
            if _fence_close(line, fence_char, fence_len):
                if line_end <= limit:
                    best = max(best, line_end)
                fence_char = ""
                fence_len = 0
            offset += len(raw_line)
            continue
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            if pending_paragraph_end and pending_paragraph_end <= limit:
                best = max(best, pending_paragraph_end)
            pending_paragraph_end = 0
            fence = fence_match.group(1)
            fence_char = fence[0]
            fence_len = len(fence)
        elif _HEADING_RE.match(line):
            if pending_paragraph_end and pending_paragraph_end <= limit:
                best = max(best, pending_paragraph_end)
            pending_paragraph_end = 0
            if 0 < offset <= limit:
                best = max(best, offset)
        elif not line.strip():
            if pending_paragraph_end and pending_paragraph_end <= limit:
                best = max(best, pending_paragraph_end)
            pending_paragraph_end = 0
        else:
            pending_paragraph_end = line_end
        offset += len(raw_line)
    if not fence_char and pending_paragraph_end and pending_paragraph_end <= limit:
        best = max(best, pending_paragraph_end)
    return best


def truncate_markdown(content: str, limit: int, marker: str = "") -> str:
    text = content or ""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = _markdown_cut_offset(text, limit)
    if cut > 0:
        body = text[:cut].rstrip()
        if body:
            return body + marker
    return text[:limit] + marker
