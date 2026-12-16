from __future__ import annotations

import re

from src.domains.runtime.engine.payload_guard import (
    _LAUNCHER_VALUE_OPTS,
    _LAUNCHER_WORDS,
)

_HEREDOC_OPENER_RE = re.compile(
    r"<<-?[ \t]*(?P<quote>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_-]*)[ \t]*(?P=quote)"
)


def _mask_range(text: str, start: int, end: int, *, keep_newlines: bool = True) -> str:
    if end <= start:
        return text
    piece = text[start:end]
    if keep_newlines:
        masked = "".join(ch if ch == "\n" else " " for ch in piece)
    else:
        masked = " " * len(piece)
    return text[:start] + masked + text[end:]


def _quoted_span_end(text: str, start: int) -> int:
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
    if "<<" not in text:
        return
    consumed: list[tuple[int, int]] = []
    matches = list(_HEREDOC_OPENER_RE.finditer(text))
    idx = 0
    while idx < len(matches):
        m = matches[idx]
        if any(start <= m.start() < end for start, end in consumed):
            idx += 1
            continue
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
    ranges = [(s, e) for s, e, closed, _opener in _heredoc_blocks(command) if closed]
    result = command
    for start, end in reversed(_merged_ranges(ranges)):
        result = _mask_range(result, start, end)
    return result


_PYTHON_C_RE = re.compile(
    r"\bpython(?:3(?:\.\d+)?)?((?:\s+-{1,2}[\w=-]+)*)\s+-c\s+(?=['\"])"
)


def mask_python_c_literals(command: str) -> str:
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
        # 内容 [i+1, j) 替换为空白，保留引号对
            continue
        result = _mask_range(result, i + 1, j, keep_newlines=False)
    return result



_PATH_STOP_CHARS = " \t\n;&|<>(){}"


def _read_token(text: str, start: int) -> tuple[str, int]:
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
        j = i + 1
        if j < n and text[j] == ">":
            j += 1
        if j < n and text[j] == "&":
            k = j + 1
            while k < n and text[k].isdigit():
                k += 1
            i = max(j + 1, k)
            continue
        k = j
        while k < n and text[k] in " \t":
            k += 1
        token, nxt = _read_token(text, k)
        if token and token not in seen:
            seen.add(token)
            targets.append(token)
        i = nxt if nxt > k else k + 1
    return targets


# 下游若对整条命令做路径/长驻进程关键字扫描，会把正文误判为命令/进程。
# 这里提供唯一实现区分两者：写文件型调用只保留命令主体、目标路径与重定向。
#: sed 默认是读操作（仅 `sed -i` 写文件，但已有重定向/写词覆盖），不在此列。

_FILE_WRITE_WORDS = frozenset({"tee", "dd", "cp", "mv", "install"})
#: 会把「引号数据」写入目标（或打印）的命令：其引号段不参与进程/路径扫描。
_DATA_ARG_WORDS = frozenset({"echo", "printf", "cat", "tee", "sed"})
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


#: 启动器包装词：其后的词仍处于命令位置（`sudo nohup cmd`、`busybox nohup sleep 9`）。
#: 基础集合与 payload_guard 共用同一份（单一事实源）；timeout 是额外补入——它的时长
#: 参数是无 `-` 前缀的位置参数，payload_guard 的选项跳值机制覆盖不了它。
_LAUNCH_WRAPPERS = _LAUNCHER_WORDS | {"timeout"}
#: 各包装词在命令词之前额外吃掉的位置参数个数：`timeout 300 cmd` / `timeout 5s cmd`
#: 的时长参数不带 `-`，只靠选项跳值会把它当成命令词（`timeout 5s` 更认不出是数字）。
_LAUNCH_WRAPPER_POSITIONAL_ARGS = {"timeout": 1}


def _skip_wrapper_args(tokens: list[str], i: int, wrapper: str) -> int:
    """定位包装词的命令词位置：先跳带值选项，再跳该包装词的位置参数。"""
    value_opts = _LAUNCHER_VALUE_OPTS.get(wrapper, frozenset())
    n = len(tokens)
    while i < n:
        tok = tokens[i].strip("'\"")
        if tok.startswith("-"):
            i += 2 if tok in value_opts else 1
            continue
        if "=" in tok and not tok.startswith("="):
            i += 1
            continue
        break
    remaining = _LAUNCH_WRAPPER_POSITIONAL_ARGS.get(wrapper, 0)
    while remaining and i < n:
        i += 1
        remaining -= 1
    return i


def _iter_command_words(tokens: list[str]):
    """逐个产出「命令位置词」——首命令词与后台判定的唯一穿透实现。

    包装词本身也产出：nohup/setsid 既是包装词又是后台启动器，由调用方按各自语义
    判定；产出的最后一个词才是被执行的命令词。一次穿透只留这一个答案，
    ``timeout 300 nohup ./run.sh`` 不会再出现「首命令词=timeout、后台=是」。
    """
    i, n = 0, len(tokens)
    while i < n:
        token = tokens[i]
        word = token.strip("'\"").rsplit("/", 1)[-1].lower()
        if not word:
            i += 1
            continue
        if word in _LAUNCH_WRAPPERS:
            yield word
            i = _skip_wrapper_args(tokens, i + 1, word)
            continue
        if token.startswith("-") or word.isdigit():
            i += 1
            continue
        if "=" in token and not token.startswith("="):
            i += 1
            continue
        yield word
        return
    return


def _first_command_word(command: str) -> str:
    words = list(_iter_command_words((command or "").strip().split()))
    return words[-1] if words else ""


def _shell_segment_spans(text: str) -> list[tuple[int, int, str]]:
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
    for start, end, sep in _shell_segment_spans(text):
        yield text[start:end], sep


def _is_interpreter_word(word: str) -> bool:
    w = (word or "").strip("'\"").rsplit("/", 1)[-1].lower()
    if not w:
        return False
    if w in _INTERPRETER_WORDS:
        return True
    return w.startswith("python")


def _heredoc_should_mask(text: str, opener_pos: int) -> bool:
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
    text = mask_heredoc_bodies(command)
    words: set[str] = set()
    for seg, _sep in _iter_shell_segments(text):
        word = _first_command_word(seg)
        if word:
            words.add(word)
    return words


def is_file_write_command(command: str) -> bool:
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
    for body_start, _body_end, closed, opener in _heredoc_blocks(text):
        if not closed and _heredoc_should_mask(text, opener):
            return _mask_range(text, body_start, len(text))
    return text


def _mask_data_heredoc_bodies(text: str) -> str:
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
    return "".join(
        _mask_data_literals_in_segment(seg) + sep
        for seg, sep in _iter_shell_segments(text)
    )


def command_for_process_scan(command: str) -> str:
    if not command:
        return command
    text = _mask_cli_data_arguments(command)
    if not is_file_write_command(command):
        return text
    text = _mask_unclosed_heredoc_tail(text)
    text = _mask_data_heredoc_bodies(text)
    text = _mask_data_quoted_literals(text)
    return text


# ═══════════════ shell 层操作符判定（后台执行）═══════════════════════════
# heredoc 正文与引号内文本是数据，不是 shell 执行的命令：其中的单个 `&`（如
# Python 集合交集 `a & b`）、`nohup`、`setsid` 都不构成后台执行。判定入口用下面
# 的独立掩码，复用 command_for_process_scan() 的文本会误判——它对解释器刻意保留
# heredoc 正文，供下游长驻进程关键字扫描。

#: 后台启动器：出现在命令位置即表示该段以脱离当前会话的方式启动。
_BACKGROUND_LAUNCHERS = frozenset({"nohup", "setsid"})


def _mask_quoted_spans(text: str) -> str:
    """引号内字面量替换为空白（保留换行），引号本身保留以便分段仍认边界。"""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch in "'\"":
            end = _quoted_span_end(text, i)
            if end == -1:  # 未闭合：其后全部视为引号内文本
                out.append(ch)
                out.append("".join(c if c == "\n" else " " for c in text[i + 1:]))
                return "".join(out)
            out.append(ch)
            out.append("".join(c if c == "\n" else " " for c in text[i + 1:end]))
            out.append(text[end])
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mask_non_shell_text(command: str) -> str:
    """剥离 heredoc 正文与引号内文本（保留换行），只留真实 shell 层文本。

    ``<<EOF`` / ``<<'EOF'`` / ``<<"EOF"`` / ``<<-EOF`` 的正文一律掩码——不论正文
    消费方是 `cat` 还是解释器，也不论定界符是否闭合（未闭合时掩到文末）。操作符判定
    只看本命令行：正文里的字符由 `cat` 写入或由解释器解析，不构成本行的作业控制。

    判 shell 操作符（``&`` / ``nohup`` / ``setsid``）用本函数；判长驻进程关键字用
    ``command_for_process_scan()``，两者掩码范围刻意不同。
    """
    if not command:
        return command
    text = command
    ranges = [(start, end) for start, end, _closed, _opener in _heredoc_blocks(text)]
    for start, end in reversed(_merged_ranges(ranges)):
        text = _mask_range(text, start, end)
    return _mask_quoted_spans(text)


def _has_background_operator(text: str) -> bool:
    """真实 shell 层的单个 ``&``：排除 ``&&``、``2>&1``、``&>`` 与转义的字面量。"""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch != "&":
            i += 1
            continue
        prev = text[i - 1] if i else ""
        nxt = text[i + 1] if i + 1 < n else ""
        if nxt == "&":          # && 逻辑与连接符
            i += 2
            continue
        if nxt == ">" or prev == ">":  # &> 重定向 / 2>&1 描述符复制
            i += 1
            continue
        return True
    return False


def _segment_launches_background(segment: str) -> bool:
    """命令位置是否为 nohup / setsid；作为参数出现（`echo nohup`）不算。

    启动器包装词的带值选项（`sudo -u app`、`timeout -k 10`）连同其取值一起跳过
    ——否则取值会被当成命令词，`sudo -u app nohup ./run.sh` 判漏成前台。
    """
    tokens = segment.split()
    for word in _iter_command_words(tokens):
        if word in _BACKGROUND_LAUNCHERS:
            return True
    return False


def is_background_command(command: str) -> bool:
    """后台执行判定入口：真实 shell 层是否有 ``&`` 作业或 ``nohup`` / ``setsid``。

    ``python - <<'EOF' … a & b … EOF`` 是前台命令（heredoc 正文里的交集运算符），
    不得判成后台执行。
    """
    if not command:
        return False
    text = mask_non_shell_text(command)
    if _has_background_operator(text):
        return True
    return any(_segment_launches_background(seg) for seg, _sep in _iter_shell_segments(text))
