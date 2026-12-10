import re

_MAX_DATA_ROWS = 15


def _split_table_row(line: str) -> list[str]:
    body = line.strip().strip("|")
    return [c.strip().replace("\\|", "|") for c in body.split("|")]


def _row_is_sep(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells)


def _table_rows(block: list[str]) -> list[list[str]]:
    rows = [_split_table_row(b) for b in block]
    return [r for r in rows if not _row_is_sep(r)]


def _table_fallback_lines(block: list[str]) -> list[str]:
    rows = _table_rows(block)
    if not rows:
        return []
    out = ["**" + " ｜ ".join(rows[0]) + "**"]
    for r in rows[1:]:
        out.append("- " + " ｜ ".join(r))
    return out


def to_lark_md(text: str, max_len: int = 2000) -> str:
    text = re.sub(r"<at\s+id=[^>]+>\s*</at>\s*", "", text or "")
    lines = text.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    in_code = False
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            out.append(line)
            i += 1
            continue
        if stripped.startswith("|"):
            block, j = [], i
            while j < n and lines[j].strip().startswith("|"):
                block.append(lines[j].strip())
                j += 1
            if len(block) >= 2 and any(_row_is_sep(_split_table_row(b)) for b in block):
                out.extend(_table_fallback_lines(block))
                i = j
                continue
            out.append(line)
            i += 1
            continue
        m = re.match(r"^#{1,6}\s+(.*)$", stripped)
        if m:
            out.append("**" + m.group(1).strip() + "**")
            i += 1
            continue
        if re.fullmatch(r"[-*_]{3,}", stripped):
            i += 1
            continue
        out.append(line)
        i += 1

    result = "\n".join(out)
    if max_len and len(result) > max_len:
        cut = result[:max_len]
        pos = cut.rfind("\n")
        result = cut[:pos] if pos > 0 else cut
    return result


def _build_column_set(block: list[str]) -> dict | None:
    rows = _table_rows(block)
    if not rows:
        return None
    header = rows[0]
    data = rows[1:]
    total = len(data)
    ncols = len(header)
    if ncols == 0 or ncols > 5:
        return None
    truncated = total > _MAX_DATA_ROWS
    data = data[:_MAX_DATA_ROWS]
    columns = []
    for ci in range(ncols):
        hcell = header[ci] if ci < len(header) else ""
        lines = ["**" + (hcell or "") + "**"]
        for r in data:
            cell = r[ci] if ci < len(r) else ""
            lines.append((cell.replace("\n", " · ").strip()) or "—")
        if truncated and ci == 0:
            lines.append(f"… 共 {total} 行")
        weight = max(1, min(5, max((len(l) for l in lines), default=1)))
        columns.append({
            "tag": "column",
            "width": "weighted",
            "weight": weight,
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
        })
    return {"tag": "column_set", "columns": columns}


def _flush_text(buf: list[str], elements: list, max_len: int):
    if not buf:
        return
    text = to_lark_md("\n".join(buf), max_len)
    if text.strip():
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": text}})
    buf.clear()


def to_lark_elements(text: str, max_len: int = 2000) -> list[dict]:
    text = re.sub(r'<at\s+id=\s*></at>', '', text or '')
    lines = text.split("\n")
    elements: list[dict] = []
    buf: list[str] = []
    buf_len = 0
    i, n = 0, len(lines)
    in_code = False
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            if buf_len + len(line) > max_len:
                _flush_text(buf, elements, max_len)
                buf_len = 0
            buf.append(line)
            buf_len += len(line)
            i += 1
            continue
        if stripped.startswith("|"):
            block, j = [], i
            while j < n and lines[j].strip().startswith("|"):
                block.append(lines[j].strip())
                j += 1
            if len(block) >= 2 and any(_row_is_sep(_split_table_row(b)) for b in block):
                cs = _build_column_set(block)
                if cs is not None:
                    _flush_text(buf, elements, max_len)
                    buf_len = 0
                    elements.append(cs)
                else:
                    fallback = _table_fallback_lines(block)
                    if buf_len + sum(len(x) for x in fallback) > max_len:
                        _flush_text(buf, elements, max_len)
                        buf_len = 0
                    buf.extend(fallback)
                    buf_len += sum(len(x) for x in fallback)
                i = j
                continue
            buf.append(line)
            buf_len += len(line)
            i += 1
            continue
        m = re.match(r"^#{1,6}\s+(.*)$", stripped)
        if m:
            adapted = "**" + m.group(1).strip() + "**"
            if buf_len + len(adapted) > max_len:
                _flush_text(buf, elements, max_len)
                buf_len = 0
            buf.append(adapted)
            buf_len += len(adapted)
            i += 1
            continue
        if re.fullmatch(r"[-*_]{3,}", stripped):
            i += 1
            continue
        if buf_len + len(line) > max_len:
            _flush_text(buf, elements, max_len)
            buf_len = 0
        buf.append(line)
        buf_len += len(line)
        i += 1
    _flush_text(buf, elements, max_len)
    return elements
