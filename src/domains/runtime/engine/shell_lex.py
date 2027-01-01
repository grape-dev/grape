"""payload_guard 的 shell 词法单一实现。

引号还原、单 token 剥离、外层解包与引号感知分词只在这里实现一次：同一命令名若在不同
入口得到不同词面值，命令词定位会读成带引号的字面串，取回→解释器判定随之漏判。
"""
from __future__ import annotations

import re

# shell 在把词交给命令前会剥引号、展开反斜杠与引用前缀，相邻的段拼成同一个词：
# `'con'figs`、`con''figs`、`$'conf'igs`、`$"configs"` 都喂给命令 `configs`。
# 单引号段内一律字面；双引号段内只对 `$`、`` ` ``、`\"`、`\\` 去反斜杠；`$'...'`
# （ANSI-C）额外解码 `\xHH` / `\ooo` / `\uHHHH` 等转义。
_ANSI_C_ESCAPE = {
    "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r",
    "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _entries_from_text(text: str) -> list[tuple[str, int, int]]:
    return [(ch, idx, idx + 1) for idx, ch in enumerate(text or "")]


def _text_from_entries(entries: list[tuple[str, int, int]]) -> str:
    return "".join(ch for ch, _start, _end in entries)


def find_closing_quote_entries(entries: list[tuple[str, int, int]],
                                start: int, quote: str, ansi: bool) -> int:
    i, n = start, len(entries)
    while i < n:
        ch = entries[i][0]
        if (ansi or quote == '"') and ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i
        i += 1
    return -1


def decode_double_quotes_entries(
        inner: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    i, n = 0, len(inner)
    while i < n:
        ch = inner[i][0]
        if ch == "\\" and i + 1 < n and inner[i + 1][0] in '$`"\\\n':
            if inner[i + 1][0] != "\n":
                out.append((inner[i + 1][0], inner[i][1], inner[i + 1][2]))
            i += 2
            continue
        out.append(inner[i])
        i += 1
    return out


def decode_ansi_c_entries(
        inner: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    text = _text_from_entries(inner)
    out: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(inner[i])
            i += 1
            continue
        nx = text[i + 1]
        if nx in _ANSI_C_ESCAPE:
            out.append((_ANSI_C_ESCAPE[nx], inner[i][1], inner[i + 1][2]))
            i += 2
            continue
        match = re.match(r"[0-9A-Fa-f]{1,2}", text[i + 2:]) if nx == "x" else None
        if nx == "u":
            match = re.match(r"[0-9A-Fa-f]{1,4}", text[i + 2:])
        elif nx == "U":
            match = re.match(r"[0-9A-Fa-f]{1,8}", text[i + 2:])
        elif nx in "01234567":
            match = re.match(r"[0-7]{1,3}", text[i + 1:])
        if match:
            base = 8 if nx in "01234567" else 16
            offset = 1 if base == 8 else 2
            consumed = offset + len(match.group(0))
            try:
                decoded_ch = chr(int(match.group(0), base))
            except ValueError:
                decoded_ch = None
            if decoded_ch is not None:
                out.append((decoded_ch, inner[i][1],
                            inner[i + consumed - 1][2]))
            i += consumed
            continue
        out.append((nx, inner[i][1], inner[i + 1][2]))
        i += 2
    return out


def undouble_quotes_entries(
        entries: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    i, n = 0, len(entries)
    while i < n:
        ch = entries[i][0]
        ansi = False
        if ch == "$" and i + 1 < n and entries[i + 1][0] in ("'", '"'):
            i += 1
            ch = entries[i][0]
            ansi = ch == "'"
        if ch in ("'", '"'):
            end = find_closing_quote_entries(entries, i + 1, ch, ansi)
            if end == -1:
                out.append(entries[i])
                i += 1
                continue
            inner = entries[i + 1:end]
            if ansi:
                out.extend(decode_ansi_c_entries(inner))
            elif ch == '"':
                out.extend(decode_double_quotes_entries(inner))
            else:
                out.extend(inner)
            i = end + 1
            continue
        if ch == "\\" and i + 1 < n:
            if entries[i + 1][0] != "\n":
                out.append((entries[i + 1][0], entries[i][1], entries[i + 1][2]))
            i += 2
            continue
        out.append(entries[i])
        i += 1
    return out


def decode_ansi_c(text: str) -> str:
    return _text_from_entries(decode_ansi_c_entries(_entries_from_text(text)))


def _decode_double_quotes(text: str) -> str:
    return _text_from_entries(decode_double_quotes_entries(_entries_from_text(text)))


def _find_closing_quote(text: str, start: int, quote: str, ansi: bool) -> int:
    return find_closing_quote_entries(_entries_from_text(text), start, quote, ansi)


def undouble_quotes(text: str) -> str:
    return _text_from_entries(undouble_quotes_entries(_entries_from_text(text)))


def strip_quotes(token: str) -> str:
    """单 token 还原为词面值，供命令词、文件名、选项比对。"""
    return undouble_quotes(token or "").strip().strip("\"'").strip()


def unwrap_quotes(text: str) -> str:
    """剥掉整段脚本外层的成对引号。

    相邻同种引号可以叠任意层（`''''curl''''` 仍是 `curl`），故不设固定层数上限；
    每轮首尾各去一个字符，串长严格递减保证终止。
    """
    s = (text or "").strip()
    while len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
        quote = s[0]
        s = s[1:-1].strip()
        if quote == '"':
            s = s.replace('\\"', '"').replace("\\'", "'").strip()
    return s


def split_segments(text: str) -> list[tuple[str, str]] | None:
    """按 `|` / `;` / `&&` / `||` / 换行切段，引号内的分隔符不算。"""
    segs: list[tuple[str, str]] = []
    sep = ""
    buf: list[str] = []
    quote = ""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in "|;&\n":
            j = i
            while j < n and text[j] == ch:
                j += 1
            if ch == "|":
                cur_sep = "||" if j - i >= 2 else "|"
            elif ch == "&":
                cur_sep = "&&" if j - i >= 2 else "&"
            else:
                cur_sep = ";"
            segs.append((sep, "".join(buf)))
            sep = cur_sep
            buf = []
            i = j
            continue
        buf.append(ch)
        i += 1
    if quote:
        return None
    segs.append((sep, "".join(buf)))
    return segs


def word_tokens(text: str) -> list[str]:
    """按 shell 词边界切词：空白只在引号、命令替换、参数展开、反引号之外才是分隔符。

    `$(echo /app)/configs` 是一个词；按空白切会把构造与敏感根拆到两个词，兜底失效。
    """
    toks: list[str] = []
    buf: list[str] = []
    quote = ""
    depth = 0
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if depth:
            buf.append(ch)
            if ch == "$" and i + 1 < n and text[i + 1] in "({":
                buf.append(text[i + 1])
                depth += 1
                i += 2
                continue
            if ch in ")}":
                depth -= 1
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            buf.append(ch)
            buf.append(text[i + 1])
            depth += 1
            i += 2
            continue
        if ch == "`":
            buf.append(ch)
            i += 1
            while i < n and text[i] != "`":
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i])
                    buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(text[i])
                i += 1
            if i < n:
                buf.append("`")
                i += 1
            continue
        if ch.isspace():
            if buf:
                toks.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        toks.append("".join(buf))
    return toks