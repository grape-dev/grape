"""Bash 命令「目标路径」语法感知提取（Issue #757 / #5991 / #6019）。

背景：Agent 运行环境工具执行层此前的命令路径解析按裸文本扫描，heredoc
（`cat > file <<EOF ... EOF`）正文与 `python3 -c '<script>'` 字符串字面量中的
路径字符串（如 `skills/issue/references/issue-runbook.md`）被误判为命令目标
路径，导致 bash 工具报「从命令中解析目标路径失败」（Agent feedback #610）。

Issue #5991 / #6019：写入文件正文里的普通代码文本（如 `start(...)`、
`newGame()`、`re-` 前缀方法调用、`pytest`）还会被下游「服务类命令/长驻进程
关键字」扫描命中，误判为运维启动命令。修复原则是区分「写入正文」与「执行
命令」：写文件型调用只保留命令主体、目标路径与重定向，正文作为数据不参与
路径/长驻进程解析；真实执行命令（含 `python3 -m http.server`、`npm run dev`、
`node server.js`、`pytest`）保持原样，识别与拦截能力不回退。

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
    r"<<-?[ \t]*(?P<quote>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_-]*)[ \t]*(?P=quote)"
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


def _quoted_span_end(text: str, start: int) -> int:
    """返回 text[start] 处引号的配对结束引号下标；未闭合返回 -1。

    单引号内无转义；双引号内 `\\` 转义下一字符。全模块引号扫描共用此实现。
    """
    if start >= len(text) or text[start] not in ("'", '"'):
        return -1
    quote = text[start]
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return i
        elif ch == "'":
            return i
        i += 1
    return -1


def _unescape_double_quoted(segment: str) -> str:
    """去掉双引号字面量内的反斜杠转义。"""
    out: list[str] = []
    i, n = 0, len(segment)
    while i < n:
        ch = segment[i]
        if ch == "\\" and i + 1 < n:
            out.append(segment[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _starts_inside_quote(
    text: str, pos: int, skip_ranges: list[tuple[int, int]]
) -> bool:
    """``text[pos]`` 是否落在引号区间内（跳过已解析的 heredoc 正文区间）。

    引号内的 ``<<`` 是数据（如 ``printf 'cat <<EOF' > f``），不能当作 heredoc
    opener；未闭合引号保守视为其后的文本都在引号内。heredoc 正文里的零散引号
    不属于命令语法，按 ``skip_ranges`` 跳过，避免影响后续真实 opener 判定。
    """
    i = 0
    n = len(text)
    while i < pos:
        skipped = False
        for start, end in skip_ranges:
            if start <= i < end:
                i = end
                skipped = True
                break
        if skipped:
            continue
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in "'\"":
            end = _quoted_span_end(text, i)
            if end == -1:
                return True
            if pos <= end:
                return True
            i = end + 1
            continue
        i += 1
    return False


def _heredoc_blocks(text: str):
    """逐个产出 heredoc 正文区间 ``(body_start, body_end, closed)``。

    单一 heredoc 扫描实现：`mask_heredoc_bodies` 与未闭合尾部剥离都基于它。
    - ``body_start``：定界符行之后正文起始偏移；
    - ``body_end``：闭合时为结束定界符行起始偏移，未闭合时为 ``len(text)``；
    - ``closed``：是否找到独立结束定界符行。
    """
    if "<<" not in text:
        return
    consumed: list[tuple[int, int]] = []
    matches = list(_HEREDOC_OPENER_RE.finditer(text))
    idx = 0
    while idx < len(matches):
        m = matches[idx]
        # 正文里的伪定界符（如 heredoc 内容中的 `<<FAKE`）不是新的 heredoc：
        # 若 opener 落在已解析的正文区间内，跳过，避免其结束行把真实命令吞掉。
        if any(start <= m.start() < end for start, end in consumed):
            idx += 1
            continue
        # 引号数据里的 `<<word`（如 `printf 'cat <<EOF' > f`）是字面量，不是
        # heredoc opener；否则未闭合尾部剥离会从该点掩到文本末尾，吞掉其后的
        # 真实长驻命令。
        if _starts_inside_quote(text, m.start(), consumed):
            idx += 1
            continue
        nl = text.find("\n", m.end())
        if nl == -1:
            idx += 1
            continue
        # 同一命令行的多个 heredoc（`cat <<A <<B`）：正文按 opener 出现顺序
        # 依次排布，须顺序消费，不能用同一 body_start 各自找结束行（否则正文
        # 内恰好等于后续定界符的行会提前收尾，漏掩真正的正文）。
        line_openers: list[re.Match] = []
        j = idx
        while j < len(matches) and matches[j].start() < nl:
            mm = matches[j]
            if not any(start <= mm.start() < end for start, end in consumed) \
                    and not _starts_inside_quote(text, mm.start(), consumed):
                line_openers.append(mm)
            j += 1
        body_start = nl + 1
        for mm in line_openers:
            close_re = re.compile(
                r"^[ \t]*" + re.escape(mm.group("delim")) + r"[ \t]*$"
            )
            pos = body_start
            closed = False
            body_end = len(text)
            after_close = len(text)
            while pos <= len(text):
                line_end = text.find("\n", pos)
                line = text[pos:] if line_end == -1 else text[pos:line_end]
                if close_re.match(line):
                    closed = True
                    body_end = pos
                    after_close = len(text) if line_end == -1 else line_end + 1
                    break
                if line_end == -1:
                    break
                pos = line_end + 1
            consumed.append((body_start, body_end))
            yield body_start, body_end, closed, mm.start()
            if not closed:
                body_start = len(text)
                break
            body_start = after_close
        idx = j


def _merged_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠/相邻区间，保持升序，避免 heredoc 正文里的伪定界符重复切片。"""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def mask_heredoc_bodies(command: str) -> str:
    """把闭合 heredoc 的定界内容块替换为等长空白（保留换行）。

    规则：
    - 定界符行（`<<DELIM` / `<<'DELIM'` / `<<"DELIM"` / `<<-DELIM`）之后，
      至「定界符独立行」结束（`<<-` 允许该行前导 tab）。
    - 未闭合（找不到结束行）保守不剥离，原样返回。
    - 多个 heredoc 逐个处理（区间合并后从后向前切片）。
    """
    ranges = [(s, e) for s, e, closed, _opener in _heredoc_blocks(command) if closed]
    result = command
    for start, end in reversed(_merged_ranges(ranges)):
        result = _mask_range(result, start, end)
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
        j = _quoted_span_end(result, i)
        if j == -1:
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
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"":
            end = _quoted_span_end(text, i)
            if end == -1:
                content = text[i + 1:]
                token_chars.append(_unescape_double_quoted(content) if ch == '"' else content)
                return "".join(token_chars), n + 1
            content = text[i + 1:end]
            token_chars.append(_unescape_double_quoted(content) if ch == '"' else content)
            i = end + 1
            continue
        if ch == "\\" and i + 1 < n:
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
            end = _quoted_span_end(text, i)
            if end == -1:
                break
            i = end + 1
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
#: 仅收 Spec 列举的写文件命令（tee/dd/cp/mv/install）；touch/truncate 无正文、
#: sed 默认是读操作（仅 `sed -i` 写文件，但已有重定向/写词覆盖），不在此列。
_FILE_WRITE_WORDS = frozenset({"tee", "dd", "cp", "mv", "install"})
#: 会把「引号数据」写入目标（或打印）的命令：其引号段不参与进程/路径扫描。
_DATA_ARG_WORDS = frozenset({"echo", "printf", "cat", "tee", "sed"})
#: heredoc 数据载体命令：`cat/tee <<EOF` 的正文是数据。
_HEREDOC_DATA_WORDS = frozenset({"cat", "tee", "dd"})
#: 解释器命令：`bash <<EOF` / `cat <<EOF | bash` 的正文是被执行的脚本，
#: 属于真实命令，必须保留参与长驻进程扫描，不得当作写入数据掩码。
_INTERPRETER_WORDS = frozenset({
    "sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh",
    "node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "rscript",
})
#: 数据型 CLI 参数（`--json '...'` 等）：其引号值是数据（反馈/评论正文），
#: 不是被执行命令，不参与长驻进程关键字扫描。
_CLI_DATA_FLAGS = (
    "--json", "--body", "--message", "--description", "--title",
    "--content", "--comment", "--notes", "--text",
)
_CLI_DATA_FLAG_RE = re.compile(
    r"(?<![\w-])(" + "|".join(re.escape(f) for f in _CLI_DATA_FLAGS) + r")\s+"
)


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


def _shell_segment_spans(text: str) -> list[tuple[int, int, str]]:
    """按 shell 分隔符切段并返回 ``(segment_start, segment_end, separator)``。

    引号内的 `;` / `&&` / `|` 是字面量，不得切段；分隔符区间保留偏移，供需要
    定位「某偏移落在哪一段」的调用方使用（如 heredoc 消费命令判定）。
    """
    i, n, start = 0, len(text), 0
    spans: list[tuple[int, int, str]] = []
    while i < n:
        ch = text[i]
        if ch in "'\"":
            end = _quoted_span_end(text, i)
            if end == -1:
                i = n
                break
            i = end + 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch in ";&|\n":
            op_start = i
            if i + 1 < n and text[i + 1] == ch and ch in ";&|":
                i += 2
            else:
                i += 1
            spans.append((start, op_start, text[op_start:i]))
            start = i
            continue
        i += 1
    spans.append((start, len(text), ""))
    return spans


def _iter_shell_segments(text: str):
    """按 shell 分隔符切段，**尊重引号与转义**，逐段产出 ``(segment, separator)``。

    引号内的 `;` / `&&` / `|` 是字面量，不得切段；分隔符随段返回以保持原文。
    统一供「写文件命令词识别」与「数据字面量剥离」复用，避免多处引号/分隔逻辑。
    """
    for start, end, sep in _shell_segment_spans(text):
        yield text[start:end], sep


def _is_interpreter_word(word: str) -> bool:
    """命令词是否为脚本解释器（`bash` / `sh` / `python3` / `node` 等）。"""
    w = (word or "").strip("'\"").rsplit("/", 1)[-1].lower()
    if not w:
        return False
    if w in _INTERPRETER_WORDS:
        return True
    return w.startswith("python")


def _heredoc_should_mask(text: str, opener_pos: int) -> bool:
    """该 heredoc 的正文是否属于「被写入数据」而应从进程扫描中掩码。

    仅当 heredoc 的消费命令是数据载体（`cat`/`tee`/`dd`）、且其下游管道目标
    不是解释器时，正文才是写入数据；消费命令是解释器（`bash <<EOF`）或正文经
    管道交给解释器（`cat <<EOF | bash`）时，正文是被执行的脚本，必须保留。
    其余未知消费命令保守保留正文（宁可少掩，不可漏判真实命令）。
    """
    line_start = text.rfind("\n", 0, opener_pos) + 1
    line_end = text.find("\n", opener_pos)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    rel = opener_pos - line_start
    spans = _shell_segment_spans(line)
    idx = None
    for k, (start, end, _sep) in enumerate(spans):
        if start <= rel <= end:
            idx = k
            break
    if idx is None:
        return False
    consumer = _first_command_word(line[spans[idx][0]:spans[idx][1]])
    if _is_interpreter_word(consumer):
        return False
    # 管道下游任一环节是解释器 → 正文经管道被执行，保留。
    k = idx
    while k + 1 < len(spans) and spans[k][2] == "|":
        k += 1
        if _is_interpreter_word(_first_command_word(line[spans[k][0]:spans[k][1]])):
            return False
    return consumer in _HEREDOC_DATA_WORDS


def _command_words(command: str) -> set[str]:
    """取命令各段（`|` / `&&` / `;` / `&` / 换行）的首个可执行词集合。

    用于识别管道/串联里的写文件命令（如 `echo x | tee f`）。heredoc 正文先
    剥离，避免正文里的词被当成命令；引号内的分隔符不切段。
    """
    text = mask_heredoc_bodies(command)
    words: set[str] = set()
    for seg, _sep in _iter_shell_segments(text):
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
    """把「作为写入数据」的未闭合 heredoc 剩余文本整体置空。

    `mask_heredoc_bodies` 对未闭合 heredoc 保守保留原文（避免误删真实重定向）；
    但用于「长驻进程扫描」时，写入型未闭合 heredoc 之后的内容必然是正文数据。
    解释器消费的未闭合 heredoc（`bash <<EOF`）是脚本正文，保留不掩。
    """
    for body_start, _body_end, closed, opener in _heredoc_blocks(text):
        if not closed and _heredoc_should_mask(text, opener):
            return _mask_range(text, body_start, len(text))
    return text


def _mask_data_heredoc_bodies(text: str) -> str:
    """仅掩码「作为写入数据」的闭合 heredoc 正文，保留解释器脚本正文。"""
    ranges = [
        (start, end)
        for start, end, closed, opener in _heredoc_blocks(text)
        if closed and _heredoc_should_mask(text, opener)
    ]
    result = text
    for start, end in reversed(_merged_ranges(ranges)):
        result = _mask_range(result, start, end)
    return result


def _mask_cli_data_arguments(text: str) -> str:
    """把 `--json/--body/...` 参数后的引号值置空（数据不是执行命令）。

    反馈/评论提交通过 `--json '{"body": "…"}'` 传入正文；正文里的
    `test`/`build`/`npm install` 等字样是数据，不应置位长驻进程 hint。
    仅处理引号包裹的值（可静态判定），未闭合/无引号形态保守保留。
    """
    result = text
    for match in _CLI_DATA_FLAG_RE.finditer(result):
        i = match.end()
        if i >= len(result) or result[i] not in ("'", '"'):
            continue
        end = _quoted_span_end(result, i)
        if end == -1:
            continue
        result = _mask_range(result, i + 1, end)
    return result


def _is_heredoc_delimiter_quote(text: str, quote_pos: int) -> bool:
    """``text[quote_pos]`` 是否为 heredoc 定界符（``<<'EOF'`` / ``<<-"EOF"``）。

    here-string（``<<< 'data'``）的引号是数据载荷，不是定界符，返回 False。
    """
    j = quote_pos - 1
    while j >= 0 and text[j] in " \t":
        j -= 1
    if j >= 0 and text[j] == "-":
        j -= 1
    return (
        j >= 1
        and text[j] == "<"
        and text[j - 1] == "<"
        and not (j >= 2 and text[j - 2] == "<")
    )


def _mask_data_literals_in_segment(segment: str) -> str:
    """仅当段首命令是数据载体时，把该段引号数据置空（保留引号与换行）。"""
    if _first_command_word(segment) not in _DATA_ARG_WORDS:
        return segment
    out: list[str] = []
    i, n = 0, len(segment)
    while i < n:
        ch = segment[i]
        if ch in "'\"":
            end = _quoted_span_end(segment, i)
            if end == -1:
                # 未闭合引号：保守保留（不误删命令语义）。
                out.append(segment[i:])
                break
            if _is_heredoc_delimiter_quote(segment, i):
                # heredoc 定界符是命令语法，不属于被写入正文，保留原样。
                out.append(segment[i:end + 1])
                i = end + 1
                continue
            out.append(ch)
            out.append("".join(c if c == "\n" else " " for c in segment[i + 1:end]))
            out.append(ch)
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_data_quoted_literals(text: str) -> str:
    """把 echo/printf/cat/tee/sed 段内的引号数据置空（保留引号与换行）。

    逐段判定：只有段首命令属于数据载体时才剥离该段引号；解释器内联脚本
    （`bash -c '…'` / `python -c '…'`）是真实执行的命令，必须继续参与长驻进程
    识别。分段尊重引号，`echo 'a && b' > f; bash -c 'pytest'` 不会跨段误清。
    """
    return "".join(
        _mask_data_literals_in_segment(seg) + sep
        for seg, sep in _iter_shell_segments(text)
    )


def command_for_process_scan(command: str) -> str:
    """返回「长驻进程/命令解析」可见的命令文本。

    - 数据型 CLI 参数（`--json '...'` 等）的引号值始终是数据，先掩码；
    - 非写文件型调用：仅保留上述数据参数掩码，真实命令/进程识别不回退；
    - 写文件型调用：仅剥离「作为写入数据」的正文（闭合/未闭合 heredoc、数据
      字面量），解释器消费的 heredoc（`bash <<EOF` / `cat <<EOF | bash`）正文
      是执行的脚本，保留参与扫描。
    """
    if not command:
        return command
    text = _mask_cli_data_arguments(command)
    if not is_file_write_command(command):
        return text
    # 未闭合尾部须在原始文本上判定：闭合 heredoc 掩码可能合并同行的多 heredoc
    # 区间（第一个结束定界符行被一并置空），再对掩码后文本重扫会误判为未闭合，
    # 把其后的真实命令也吞掉。
    text = _mask_unclosed_heredoc_tail(text)
    text = _mask_data_heredoc_bodies(text)
    text = _mask_data_quoted_literals(text)
    return text
