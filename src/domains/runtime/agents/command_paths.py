"""Bash 命令「目标路径」语法感知提取（Issue #757 / #5991）。

背景：Agent 运行环境工具执行层此前的命令路径解析按裸文本扫描，heredoc
（`cat > file <<EOF ... EOF`）正文与 `python3 -c '<script>'` 字符串字面量中的
路径字符串（如 `skills/issue/references/issue-runbook.md`）被误判为命令目标
路径，导致 bash 工具报「从命令中解析目标路径失败」（Agent feedback #610）。

Issue #5991：写入文件正文里的普通代码文本（如 `start(...)`、`pytest`）还会被
下游「长驻进程关键字」扫描命中，误判为长驻进程。修复原则是区分「写入正文」
与「执行命令」：写文件型调用只保留命令主体、目标路径与重定向，正文作为数据
不参与路径/长驻进程解析；真实执行命令（含 `python3 -m http.server`、
`pytest`）保持原样，长驻识别能力不回退。

本模块提供单一权威实现，供命令路径解析消费方复用：

- `mask_heredoc_bodies(command)`：heredoc 定界内容块 → 等长空白（保留换行）
- `mask_python_c_literals(command)`：`python -c` 引号脚本字面量 → 等长空白
- `extract_write_targets(command)`：剥离后仅提取命令自身重定向目标
  （`> file` / `>> file` / `&>` / `&>>` / `N>` / `N>>`）
- `is_file_write_command(command)`：判断命令是否为文件写入型调用
- `command_for_process_scan(command)`：写文件型调用仅返回命令主体 + 目标路径，
  剥离被写入正文（闭合/未闭合 heredoc、echo/printf/cat/tee 数据字面量）。

设计原则（对齐 spec 风险表）：仅剥离可静态判定的安全形态（闭合 heredoc、
引号包裹字面量），未闭合/无引号形态保守保留原文——宁可多保留，不可误删
真实重定向。`extract_write_targets` 语义不变；新函数只服务于「正文不参与
长驻进程/命令解析」。
"""
from __future__ import annotations

import re

# ── heredoc 定界符：<<-? 可选引号包裹 ───────────────────────────────────────
# 形态：<<EOF / <<'EOF' / <<"EOF" / <<-EOF / <<-'EOF' / << "EOF"（含空白）
_HEREDOC_OPENER_RE = re.compile(
    r"<<-?\s*(?P<quote>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_-]*)\s*(?P=quote)"
)


def _mask_range(text: str, start: int, end: int, *, keep_newlines: bool = True) -> str:
    """把 [start, end) 区间替换为等长空白（默认保留换行，保持行结构/偏移）。"""
    if end <= start:
        return text
    piece = text[start:end]
    if keep_newlines:
        masked = "".join(ch if ch == "\n" else " " for ch in piece)
    else:
        masked = " " * len(piece)
    return text[:start] + masked + text[end:]


def mask_heredoc_bodies(command: str) -> str:
    """把闭合 heredoc 的定界内容块替换为等长空白（保留换行）。

    规则：
    - 定界符行（`<<DELIM` / `<<'DELIM'` / `<<"DELIM"` / `<<-DELIM`）之后，
      至「定界符独立行」结束（`<<-` 允许该行前导 tab）。
    - 未闭合（找不到结束行）保守不剥离，原样返回。
    - 多个 heredoc 逐个处理。
    """
    if "<<" not in command:
        return command
    result = command
    for m in _HEREDOC_OPENER_RE.finditer(result):
        # 只处理首次命中后重扫（剥离改变文本，但空白不影响后续匹配语义）
        delim = m.group("delim")
        body_start = m.end()
        # 找到定界符所在行的行尾，正文自下一行开始
        nl = result.find("\n", body_start)
        if nl == -1:
            # 定界符行无换行 → 无正文（如命令尚未写完），不剥离
            continue
        body_start = nl + 1
        # 逐行找定界符独立行（允许前导 tab；正则从定界符行继续）
        close_re = re.compile(r"^[ \t]*" + re.escape(delim) + r"[ \t]*$")
        pos = body_start
        closed = False
        while pos <= len(result):
            line_end = result.find("\n", pos)
            if line_end == -1:
                line = result[pos:]
                next_pos = len(result) + 1
            else:
                line = result[pos:line_end]
                next_pos = line_end + 1
            if close_re.match(line):
                # 剥离 [body_start, pos)（不含结束行）
                result = _mask_range(result, body_start, pos)
                closed = True
                break
            if line_end == -1:
                break
            pos = next_pos
        if not closed:
            # 未闭合 heredoc：保守不剥离（原文可能是未写完的命令）
            continue
    return result


# ── python -c 脚本字面量 ────────────────────────────────────────────────────
# 形态：python / python3 / python3.11（可穿插其他短选项）后 -c '<script>'
_PYTHON_C_RE = re.compile(
    r"\bpython(?:3(?:\.\d+)?)?((?:\s+-{1,2}[\w=-]+)*)\s+-c\s+(?=['\"])"
)


def mask_python_c_literals(command: str) -> str:
    """把 `python[3[.x]] -c '<script>'` / `-c "<script>"` 的字面量内容替换为等长空白。

    仅处理引号包裹的字面量（可静态判定安全）；无引号/拼接形态保守保留。
    字面量内的路径字符串（如 `pathlib.Path('a/b.md')`）随之失效。
    """
    result = command
    for m in _PYTHON_C_RE.finditer(result):
        i = m.end()
        if i >= len(result):
            continue
        quote = result[i]
        if quote not in ("'", '"'):
            continue
        # 找配对结束引号（单引号内无转义；双引号处理 \" 转义）
        j = i + 1
        while j < len(result):
            ch = result[j]
            if quote == "'" and ch == "'":
                break
            if quote == '"':
                if ch == "\\":
                    j += 2
                    continue
                if ch == '"':
                    break
            j += 1
        if j >= len(result):
            # 未闭合：保守不剥离
            continue
        # 内容 [i+1, j) 替换为空白，保留引号对
        result = _mask_range(result, i + 1, j, keep_newlines=False)
    return result


# ── 重定向目标提取 ──────────────────────────────────────────────────────────

_PATH_STOP_CHARS = " \t\n;&|<>(){}"


def _read_token(text: str, start: int) -> tuple[str, int]:
    """自 start 读一个 shell token（去引号），返回 (token, next_index)。"""
    token_chars: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if ch in "'\"":
            quote = ch
            i += 1
            while i < len(text) and text[i] != quote:
                if quote == '"' and text[i] == "\\" and i + 1 < len(text):
                    token_chars.append(text[i + 1])
                    i += 2
                    continue
                token_chars.append(text[i])
                i += 1
            i += 1  # 跳过结束引号
            continue
        if ch == "\\" and i + 1 < len(text):
            token_chars.append(text[i + 1])
            i += 2
            continue
        if ch in _PATH_STOP_CHARS:
            break
        token_chars.append(ch)
        i += 1
    return "".join(token_chars), i


def extract_write_targets(command: str) -> list[str]:
    """提取命令自身的文件重定向目标路径（写入路径）。

    语义（Issue #757 Spec）：
    - 先剥离 heredoc 定界内容块与 `python -c` 引号脚本字面量，块/字面量内的
      路径字符串不参与提取；
    - 仅提取 `>` / `>>` / `&>` / `&>>` / `N>` / `N>>`（N 为 fd 号）后的目标
      token（去引号）；
    - fd 复制形态（`2>&1` / `>&2` / `1>&2`）不产生目标；
    - 无重定向返回空列表；结果保序去重。
    """
    if not command:
        return []
    text = mask_heredoc_bodies(command)
    text = mask_python_c_literals(text)

    targets: list[str] = []
    seen: set[str] = set()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"":
            # 引号内的重定向操作符是字面量（如 echo "a > b"），跳过整个引号段
            quote = ch
            i += 1
            while i < n and text[i] != quote:
                if quote == '"' and text[i] == "\\":
                    i += 2
                    continue
                i += 1
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch != ">":
            i += 1
            continue
        # 命中 '>'：判定操作符形态（向后看 >> / & / fd 复制）
        j = i + 1
        if j < n and text[j] == ">":
            j += 1
        # fd 复用：">&N" / ">>&N" —— 不产生目标
        if j < n and text[j] == "&":
            k = j + 1
            while k < n and text[k].isdigit():
                k += 1
            i = max(j + 1, k)
            continue
        # 跳过目标 token 前的空白
        k = j
        while k < n and text[k] in " \t":
            k += 1
        token, nxt = _read_token(text, k)
        if token and token not in seen:
            seen.add(token)
            targets.append(token)
        i = nxt if nxt > k else k + 1
    return targets


# ── 写文件型调用识别与正文剥离（Issue #5991）─────────────────────────────
#
# 「写入正文」是数据，不是命令：bash 写文件时，heredoc 正文 / echo|printf|
# cat|tee 的引号数据都可能包含 start(...)、pytest、build 等普通代码文本。
# 下游若对整条命令做路径/长驻进程关键字扫描，会把正文误判为命令/进程。
# 这里提供唯一实现区分两者：写文件型调用只保留命令主体、目标路径与重定向。

#: 写文件「命令主体」：命中即视为写文件型调用（即使没有显式 `>` 重定向）。
_FILE_WRITE_WORDS = frozenset({
    "tee", "dd", "cp", "mv", "install", "touch", "truncate", "sed",
})
#: 会把「引号数据」写入目标（或打印）的命令：其引号段不参与进程/路径扫描。
_DATA_ARG_WORDS = frozenset({"echo", "printf", "cat", "tee", "sed"})
#: heredoc 数据载体命令：`cat/tee <<EOF` 的正文是数据。
_HEREDOC_DATA_WORDS = frozenset({"cat", "tee", "dd"})
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|&\n]")


def _first_command_word(command: str) -> str:
    """取命令首个可执行词（跳过 `VAR=x` 赋值与常见启动器）。"""
    for tok in (command or "").strip().split():
        if tok.startswith("-"):
            continue
        if "=" in tok and not tok.startswith("="):
            continue
        if tok in {"sudo", "env", "nohup", "time", "nice", "exec", "command"}:
            continue
        return tok.strip("'\"").rsplit("/", 1)[-1].lower()
    return ""


def _command_words(command: str) -> set[str]:
    """取命令各段（`|` / `&&` / `;` / `&` / 换行）的首个可执行词集合。

    用于识别管道/串联里的写文件命令（如 `echo x | tee f`）。heredoc 正文先
    剥离，避免正文里的词被当成命令。
    """
    text = mask_heredoc_bodies(command)
    words: set[str] = set()
    for seg in _SEGMENT_SPLIT_RE.split(text):
        word = _first_command_word(seg)
        if word:
            words.add(word)
    return words


def is_file_write_command(command: str) -> bool:
    """命令是否为「写入文件」型调用。

    - 显式重定向到真实文件（`> f` / `>> f` / `&> f`，fd 复制不算）→ 是；
    - `tee` / `dd` / `cp` / `mv` / `install` 等写文件命令主体（含管道段）→ 是；
    - `cat` / `tee` / `dd` + heredoc 且无重定向，正文仍是待写入数据 → 是。

    仅用于决定「正文是否参与长驻进程/路径扫描」，不改变
    `extract_write_targets` 的既有语义。
    """
    if not command:
        return False
    if extract_write_targets(command):
        return True
    if _command_words(command) & _FILE_WRITE_WORDS:
        return True
    if "<<" in command and _first_command_word(command) in _HEREDOC_DATA_WORDS:
        return True
    return False


def _mask_unclosed_heredoc_tail(text: str) -> str:
    """把未闭合 heredoc 的剩余文本整体置空（写文件场景的正文到命令结尾）。

    `mask_heredoc_bodies` 对未闭合 heredoc 保守保留原文（避免误删真实重定向）；
    但用于「长驻进程扫描」时，未闭合 heredoc 之后的内容必然是正文数据，应当
    剥离。找不到定界符结束行时，从正文起始行掩到文本末尾。
    """
    if "<<" not in text:
        return text
    for m in _HEREDOC_OPENER_RE.finditer(text):
        delim = m.group("delim")
        nl = text.find("\n", m.end())
        if nl == -1:
            continue
        body_start = nl + 1
        close_re = re.compile(r"^[ \t]*" + re.escape(delim) + r"[ \t]*$")
        pos = body_start
        closed = False
        while pos <= len(text):
            line_end = text.find("\n", pos)
            line = text[pos:] if line_end == -1 else text[pos:line_end]
            if close_re.match(line):
                closed = True
                break
            if line_end == -1:
                break
            pos = line_end + 1
        if not closed:
            # 未闭合：正文从 body_start 一直到末尾，整体置空（保留换行）。
            return _mask_range(text, body_start, len(text))
    return text


def _mask_data_quoted_literals(text: str) -> str:
    """把 echo/printf/cat/tee/sed 的引号数据段置空（保留引号与换行）。

    这些命令的引号参数是「被写入/打印的数据」，不是命令/进程。解释器内联脚本
    （`bash -c '…'` / `python -c '…'`）不在此列——它们是真实执行的命令，必须
    继续参与长驻进程识别（真实长驻进程识别能力不回退）。
    """
    if _first_command_word(text) not in _DATA_ARG_WORDS:
        return text
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"":
            quote = ch
            j = i + 1
            while j < n:
                if quote == '"' and text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    break
                j += 1
            if j >= n:
                # 未闭合引号：保守保留（不误删命令语义）。
                out.append(text[i:])
                break
            out.append(quote)
            out.append("".join(c if c == "\n" else " " for c in text[i + 1:j]))
            out.append(quote)
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def command_for_process_scan(command: str) -> str:
    """返回「长驻进程/命令解析」可见的命令文本。

    - 非写文件型调用：原样返回（真实命令/进程识别不回退）；
    - 写文件型调用：剥离被写入正文（闭合/未闭合 heredoc、数据字面量），仅保留
      命令主体、目标路径与重定向，供下游关键字/进程扫描使用。
    """
    if not command or not is_file_write_command(command):
        return command
    text = mask_heredoc_bodies(command)
    text = _mask_unclosed_heredoc_tail(text)
    text = _mask_data_quoted_literals(text)
    return text
