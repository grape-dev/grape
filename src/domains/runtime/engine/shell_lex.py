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


def decode_ansi_c(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nx = text[i + 1]
        if nx in _ANSI_C_ESCAPE:
            out.append(_ANSI_C_ESCAPE[nx])
            i += 2
            continue
        m = re.match(r"[0-9A-Fa-f]{1,2}", text[i + 2:]) if nx == "x" else None
        if nx == "u":
            m = re.match(r"[0-9A-Fa-f]{1,4}", text[i + 2:])
        elif nx == "U":
            m = re.match(r"[0-9A-Fa-f]{1,8}", text[i + 2:])
        elif nx in "01234567":
            m = re.match(r"[0-7]{1,3}", text[i + 1:])
        if m:
            base = 8 if nx in "01234567" else 16
            offset = 1 if base == 8 else 2
            try:
                out.append(chr(int(m.group(0), base)))
            except ValueError:
                pass
            i += offset + len(m.group(0))
            continue
        out.append(nx)
        i += 2
    return "".join(out)


def _decode_double_quotes(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
            if text[i + 1] != "\n":
                out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_closing_quote(text: str, start: int, quote: str, ansi: bool) -> int:
    i, n = start, len(text)
    while i < n:
        if (ansi or quote == '"') and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def undouble_quotes(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        ansi = False
        if ch == "$" and i + 1 < n and text[i + 1] in ("'", '"'):
            i += 1
            ch = text[i]
            ansi = ch == "'"
        if ch in ("'", '"'):
            end = _find_closing_quote(text, i + 1, ch, ansi)
            if end == -1:
                out.append(ch)
                i += 1
                continue
            inner = text[i + 1:end]
            if ansi:
                out.append(decode_ansi_c(inner))
            elif ch == '"':
                out.append(_decode_double_quotes(inner))
            else:
                out.append(inner)
            i = end + 1
            continue
        if ch == "\\" and i + 1 < n:
            # 反斜杠加换行是续行：shell 把两行直接拼成一个词，不是插入空白。
            # 若保留换行，后续空白折叠会在词中间插入空格，等价路径就拼不回来。
            if text[i + 1] != "\n":
                out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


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