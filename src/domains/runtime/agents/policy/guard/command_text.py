from __future__ import annotations

import re
import shlex

_LAUNCHER_WORDS = frozenset({
    "sudo", "env", "nohup", "time", "nice", "setsid", "ionice", "exec", "xargs",
    "command", "busybox", "stdbuf", "unbuffer", "flock", "builtin", "timeout",
})
_LAUNCHER_POSITIONAL_ARGS = {"timeout": 1}
_LAUNCHER_VALUE_OPTS = {
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-c",
                       "--close-from", "-r", "--role", "-t", "--type",
                       "-h", "--host", "-D", "--chdir", "-R", "--chroot",
                       "-U", "--other-user", "-T", "--command-timeout"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid",
                         "-P", "--pgid", "-u", "--uid"}),
    "xargs": frozenset({"-i", "-I", "-l", "-L", "-n", "-P", "-s", "-a", "-d", "-E",
                        "--arg-file", "--delimiter", "--eof", "--max-args",
                        "--max-chars", "--max-lines", "--max-procs", "--replace"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "exec": frozenset({"-a"}),
    "flock": frozenset({"-w", "-E", "-c"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
}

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


def mask_python_c_literals(command: str, *, skip_when=None) -> str:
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
            continue
        if skip_when is not None and skip_when(result[i + 1:j]):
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



_FILE_WRITE_WORDS = frozenset({"tee", "dd", "cp", "mv", "install"})
_DATA_ARG_WORDS = frozenset({"echo", "printf", "cat", "tee", "sed"})
_HEREDOC_DATA_WORDS = frozenset({"cat", "tee", "dd"})
_SHELL_COMMAND_WORDS = frozenset({
    "sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh",
})
_INTERPRETER_WORDS = _SHELL_COMMAND_WORDS | frozenset({
    "node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "rscript",
})
_SHELL_WORDS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh"})
_CLI_DATA_FLAGS = (
    "--json", "--body", "--message", "--description", "--title",
    "--content", "--comment", "--notes", "--text",
)
_CLI_DATA_FLAG_RE = re.compile(
    r"(?<![\w-])(" + "|".join(re.escape(f) for f in _CLI_DATA_FLAGS) + r")\s+"
)


_LAUNCH_WRAPPERS = _LAUNCHER_WORDS


def _skip_wrapper_args(tokens: list[str], i: int, wrapper: str) -> int:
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
    remaining = _LAUNCHER_POSITIONAL_ARGS.get(wrapper, 0)
    while remaining and i < n:
        i += 1
        remaining -= 1
    return i


def _iter_command_words(tokens: list[str]):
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


_SHELL_SHORT_VALUE_OPTS = frozenset({"-o", "-O", "+o", "+O", "-W"})
_SHELL_LONG_VALUE_OPTS = frozenset({"--rcfile", "--init-file"})
_PYTHON_VALUE_OPTS = frozenset({"-W", "-X", "-o", "-O", "-m"})
_NODE_VALUE_OPTS = frozenset({
    "-r", "--require", "-C", "--conditions", "--loader", "--import",
})
_PERL_VALUE_OPTS = frozenset({"-I", "-M", "-m"})
_RUBY_VALUE_OPTS = frozenset({"-I", "-r", "-C", "-F", "-T", "-W"})
_DEFAULT_VALUE_OPTS = frozenset({"-o", "-O", "-X", "-W"})


def _interpreter_option_rules(word: str) -> tuple[frozenset[str], bool, str]:
    w = (word or "").lower()
    if w in _SHELL_COMMAND_WORDS:
        return _SHELL_SHORT_VALUE_OPTS | _SHELL_LONG_VALUE_OPTS, True, "c"
    if w.startswith("python"):
        return _PYTHON_VALUE_OPTS, False, "ce"
    if w in ("node", "nodejs", "deno", "bun"):
        return _NODE_VALUE_OPTS, False, "ce"
    if w == "perl":
        return _PERL_VALUE_OPTS, False, "ceE"
    if w == "ruby":
        return _RUBY_VALUE_OPTS, False, "ce"
    if w == "php":
        return _DEFAULT_VALUE_OPTS, False, "cer"
    if w == "lua":
        return _DEFAULT_VALUE_OPTS, False, "ce"
    return _DEFAULT_VALUE_OPTS, False, "ce"


def _interpreter_payload_flag_index(
    tokens: list[str], start: int, word: str
) -> int:
    value_opts, is_shell, short_command_chars = _interpreter_option_rules(word)
    short_value_opts = {
        opt for opt in value_opts
        if len(opt) == 2 and opt[0] in "-+"
    }
    long_flags = ("--command",) if is_shell else ("--command", "--eval")
    j = start
    n = len(tokens)
    while j < n:
        tok = _unquote_command_token(tokens[j]).strip()
        if not tok:
            j += 1
            continue
        if tok == "--":
            return -1
        if tok.startswith("--"):
            name = tok.split("=", 1)[0]
            if name in long_flags:
                return -1 if "=" in tok else j
            if "=" in tok:
                j += 1
                continue
            if tok in value_opts:
                j += 2
                continue
            j += 1
            continue
        if (
            (tok.startswith("-") or (is_shell and tok.startswith("+")))
            and tok not in ("-", "+")
        ):
            if tok in value_opts:
                j += 2
                continue
            if any(
                tok.startswith(opt) and len(tok) > len(opt)
                for opt in short_value_opts
            ):
                j += 1
                continue
            short = tok[1:]
            if any(ch in short for ch in short_command_chars):
                if is_shell and "c" not in short:
                    j += 1
                    continue
                return j
            j += 1
            continue
        return -1
    return -1


def argv_command_text(cmd: list[str]) -> str:
    tokens = [str(item or "") for item in cmd]
    if not tokens:
        return ""
    idx, word = _command_token_index(tokens)
    if idx >= 0 and word == "eval":
        return " ".join(tokens[idx + 1:])
    if idx >= 0 and _is_interpreter_word(word):
        flag_idx = _interpreter_payload_flag_index(tokens, idx + 1, word)
        if flag_idx >= 0 and flag_idx + 1 < len(tokens):
            payload = tokens[flag_idx + 1]
            if word in _SHELL_COMMAND_WORDS:
                return payload
            return shlex.join(tokens)
    return " ".join(tokens)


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
    k = idx
    while k + 1 < len(spans) and spans[k][2] == "|":
        k += 1
        if _is_interpreter_word(_first_command_word(line[spans[k][0]:spans[k][1]])):
            return False
    if consumer not in _HEREDOC_DATA_WORDS:
        return False
    targets = _segment_write_targets(line)
    if targets and _path_executed_after(mask_heredoc_bodies(text), opener_pos, targets):
        return False
    return True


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


def _mask_unclosed_heredoc_tail(
    text: str, should_mask=_heredoc_should_mask
) -> str:
    for body_start, _body_end, closed, opener in _heredoc_blocks(text):
        if not closed and should_mask(text, opener):
            return _mask_range(text, body_start, len(text))
    return text


def _mask_closed_heredoc_bodies(
    text: str, should_mask=_heredoc_should_mask
) -> str:
    ranges = [
        (start, end)
        for start, end, closed, opener in _heredoc_blocks(text)
        if closed and should_mask(text, opener)
    ]
    result = text
    for start, end in reversed(_merged_ranges(ranges)):
        result = _mask_range(result, start, end)
    return result


def _mask_data_heredoc_bodies(text: str) -> str:
    return _mask_closed_heredoc_bodies(text)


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
                out.append(segment[i:])
                break
            if _is_heredoc_delimiter_quote(segment, i):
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



_BACKGROUND_LAUNCHERS = frozenset({"nohup", "setsid"})


def _mask_quoted_spans(
    text: str,
    should_mask=None,
    *,
    mask_unclosed: bool = True,
    skip_delimiter_quote: bool = False,
) -> str:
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
            if end == -1:
                if mask_unclosed:
                    out.append(ch)
                    out.append("".join(c if c == "\n" else " " for c in text[i + 1:]))
                else:
                    out.append(text[i:])
                return "".join(out)
            should = not (
                skip_delimiter_quote and _is_heredoc_delimiter_quote(text, i)
            )
            if should and should_mask is not None:
                should = should_mask(i)
            if should:
                out.append(ch)
                out.append("".join(c if c == "\n" else " " for c in text[i + 1:end]))
                out.append(text[end])
            else:
                out.append(text[i:end + 1])
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mask_non_shell_text(command: str) -> str:
    if not command:
        return command
    text = command
    ranges = [(start, end) for start, end, _closed, _opener in _heredoc_blocks(text)]
    for start, end in reversed(_merged_ranges(ranges)):
        text = _mask_range(text, start, end)
    return _mask_quoted_spans(text)


def _has_background_operator(text: str) -> bool:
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
        if nxt == "&":
            i += 2
            continue
        if nxt == ">" or prev == ">":
            i += 1
            continue
        return True
    return False


def _segment_launches_background(segment: str) -> bool:
    tokens = segment.split()
    for word in _iter_command_words(tokens):
        if word in _BACKGROUND_LAUNCHERS:
            return True
    return False


def is_background_command(command: str) -> bool:
    if not command:
        return False
    text = mask_non_shell_text(command)
    if _has_background_operator(text):
        return True
    return any(_segment_launches_background(seg) for seg, _sep in _iter_shell_segments(text))


_TARGET_CMDS = frozenset({
    "cp", "mv", "install", "ln", "touch", "rm", "chmod", "chown", "mkdir",
    "tee", "dd", "sed", "truncate",
})
_SOURCE_TARGET_CMDS = frozenset({"cp", "mv", "install", "ln"})
_PY_EXEC_PRIMITIVES_RE = re.compile(
    r"\b(?:os\.system|os\.popen|os\.exec\w*|os\.spawn\w*|subprocess|popen|"
    r"Popen|check_call|check_output|eval|exec|execfile|__import__)\b"
)


def _command_word(tokens: list[str]) -> tuple[int, str]:
    i, n = 0, len(tokens)
    while i < n:
        token = tokens[i]
        word = token.strip("'\"").rsplit("/", 1)[-1].lower()
        if not word:
            i += 1
            continue
        if word in _LAUNCH_WRAPPERS:
            i = _skip_wrapper_args(tokens, i + 1, word)
            continue
        if token.startswith("-") or word.isdigit():
            i += 1
            continue
        if "=" in token and not token.startswith("="):
            i += 1
            continue
        return i, word
    return -1, ""


def _quote_inner_literals(text: str) -> list[str]:
    literals: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch not in ("'", '"'):
            i += 1
            continue
        end = _quoted_span_end(text, i)
        if end == -1:
            break
        literals.append(text[i + 1:end])
        i = end + 1
    return literals


def interpreter_payload(tokens: list[str], word: str) -> str:
    if not (_is_interpreter_word(word)):
        return ""
    for i, tok in enumerate(tokens):
        if tok in ("-c", "-e") and i + 1 < len(tokens):
            return " ".join(tokens[i + 1:])
        if (word in _SHELL_WORDS and tok.startswith("-") and not tok.startswith("--")
                and "c" in tok[1:] and i + 1 < len(tokens)):
            return " ".join(tokens[i + 1:])
    return ""


def _split_tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _sed_in_place(token: str) -> bool:
    if token.startswith("--"):
        return token.split("=", 1)[0].lower() == "--in-place"
    if not token.startswith("-") or token == "-":
        return False
    flags = token[1:].split(".", 1)[0]
    return "i" in flags


def extract_command_write_targets(command: str, is_sensitive=None) -> list[str]:
    if not command:
        return []
    text = mask_heredoc_bodies(command)
    text = mask_python_c_literals(text, skip_when=_has_python_exec_primitive)
    targets = extract_write_targets(text)
    for segment, _sep in _iter_shell_segments(text):
        tokens = _split_tokens(segment)
        idx, cmd = _command_word(tokens)
        if idx < 0 or cmd not in _TARGET_CMDS:
            continue
        args = tokens[idx + 1:]
        candidates: list[str] = []
        if cmd in _SOURCE_TARGET_CMDS:
            non_flag = [t for t in args if t and not t.startswith("-") and not t.startswith("+")]
            candidates = non_flag[-1:] if non_flag else []
            if is_sensitive is not None and len(non_flag) > 1:
                candidates = [a for a in non_flag[:-1] if is_sensitive(a)] + candidates
        elif cmd == "tee":
            candidates = [t for t in args if t and not t.startswith("-")]
        elif cmd == "dd":
            for token in args:
                if token.startswith("of="):
                    value = token[3:].strip("'\"")
                    if value:
                        candidates.append(value)
        elif cmd == "sed":
            if any(_sed_in_place(t) for t in args if t.startswith("-")):
                candidates = [t for t in args if t and not t.startswith("-")]
        elif cmd == "truncate":
            skip_next = False
            for token in args:
                if skip_next:
                    skip_next = False
                    continue
                if token in ("-s", "--size", "-r", "--reference"):
                    skip_next = True
                    continue
                if token and not token.startswith("-"):
                    candidates.append(token)
        else:
            candidates = [t for t in args if t and not t.startswith("-") and not t.startswith("+")]
        for candidate in candidates:
            candidate = candidate.strip("'\"")
            if not candidate:
                continue
            if candidate.isdigit() and cmd in ("chmod", "chown"):
                continue
            if candidate.startswith("/dev/"):
                continue
            if candidate not in targets:
                targets.append(candidate)
    return targets


def _has_python_exec_primitive(text: str) -> bool:
    return bool(_PY_EXEC_PRIMITIVES_RE.search(text or ""))


def _segment_tokens_with_spans(segment: str) -> list[tuple[int, int, str]]:
    tokens: list[tuple[int, int, str]] = []
    i, n = 0, len(segment)
    while i < n:
        if segment[i] in " \t\n":
            i += 1
            continue
        start = i
        while i < n and segment[i] not in " \t\n":
            ch = segment[i]
            if ch in "'\"":
                end = _quoted_span_end(segment, i)
                if end == -1:
                    i = n
                    break
                i = end + 1
                continue
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        tokens.append((start, i, segment[start:i]))
    return tokens


def _mask_interpreter_payloads(text: str) -> str:
    ranges: list[tuple[int, int]] = []
    for seg_start, seg_end, _sep in _shell_segment_spans(text):
        segment = text[seg_start:seg_end]
        tokens = _segment_tokens_with_spans(segment)
        for idx, (_ts, _te, raw) in enumerate(tokens):
            word = raw.strip("'\"").rsplit("/", 1)[-1].lower()
            if word not in _SHELL_WORDS:
                continue
            flag_idx = None
            j = idx + 1
            while j < len(tokens):
                tok = tokens[j][2].strip("'\"")
                if tok in ("-c", "-e") or (tok.startswith("-") and not tok.startswith("--")
                                           and "c" in tok[1:]):
                    flag_idx = j
                    break
                if not tok.startswith("-"):
                    break
                j += 1
            if flag_idx is None:
                continue
            j = flag_idx + 1
            if j >= len(tokens):
                continue
            ps, _pe, praw = tokens[j]
            if not praw or praw[0] not in ("'", '"'):
                continue
            close = _quoted_span_end(segment, ps)
            if close == -1:
                continue
            ranges.append((seg_start + ps + 1, seg_start + close))
    for start, end in reversed(_merged_ranges(ranges)):
        text = _mask_range(text, start, end)
    return text


def mask_command_payload(command: str) -> str:
    if not command:
        return command
    text = _mask_data_heredoc_bodies(command)
    text = _mask_interpreter_payloads(text)
    text = _mask_data_quoted_literals(text)
    return mask_python_c_literals(text, skip_when=_has_python_exec_primitive)


_INTERPRETER_EXEC_RE = re.compile(
    r"\b(?:os\.system|os\.popen|os\.exec\w*|os\.spawn\w*|subprocess|popen|"
    r"Popen|check_call|check_output|eval|exec|execfile|__import__|"
    r"child_process|spawnSync|execSync|Runtime\.getRuntime)\b"
)


def _normalize_command_path(path: str) -> str:
    text = str(path or "").strip().strip("'\"")
    if text.startswith("./"):
        text = text[2:]
    return text


def _segment_write_targets(segment: str) -> set[str]:
    targets = set(extract_write_targets(segment))
    tokens = [item[2] for item in _segment_command_tokens(segment)]
    idx, word = _command_token_index(tokens)
    if idx >= 0 and word == "tee":
        for tok in tokens[idx + 1:]:
            if not tok.startswith("-"):
                targets.add(_unquote_command_token(tok))
    elif idx >= 0 and word == "dd":
        for tok in tokens[idx + 1:]:
            if tok.startswith("of="):
                targets.add(_unquote_command_token(tok[3:]))
    return {_normalize_command_path(item) for item in targets if item.strip()}


def _segment_executes_path(segment: str, paths: set[str]) -> bool:
    spans = _segment_command_tokens(segment)
    if not spans:
        return False
    raws = [item[2] for item in spans]
    idx, word = _command_token_index(raws)
    if idx < 0:
        return False
    if not (_is_interpreter_word(word) or word in (".", "source")):
        return False
    for tok in raws[idx + 1:]:
        if _normalize_command_path(_unquote_command_token(tok)) in paths:
            return True
    return False


def _path_executed_after(scan: str, pos: int, paths: set[str]) -> bool:
    if not paths:
        return False
    for start, end, _sep in _shell_segment_spans(scan):
        if start <= pos:
            continue
        if _segment_executes_path(scan[start:end], paths):
            return True
    return False


def _pipeline_write_targets(scan: str, spans, idx: int) -> set[str]:
    end = spans[idx][1]
    k = idx
    while k + 1 < len(spans) and spans[k][2] == "|":
        k += 1
        end = spans[k][1]
    return _segment_write_targets(scan[spans[idx][0]:end])


def _segment_command_word(segment: str) -> str:
    spans = _segment_command_tokens(segment)
    if not spans:
        return ""
    raws = [_unquote_command_token(item[2]) for item in spans]
    idx, word = _command_token_index(raws)
    return word if idx >= 0 else ""


_EXECUTABLE_ARG_COMMAND_WORDS = frozenset({
    "rm", "curl", "wget", "dd", "chmod",
})


def _is_executable_arg_command(word: str) -> bool:
    w = (word or "").lower()
    return w in _EXECUTABLE_ARG_COMMAND_WORDS or w.startswith("mkfs")


def _quoted_span_carries_argument_space(scan: str, quote_pos: int) -> bool:
    end = _quoted_span_end(scan, quote_pos)
    if end == -1:
        return False
    return any(ch.isspace() for ch in scan[quote_pos + 1:end])


def _guard_segment_downstream_executed(scan: str, spans, idx: int) -> bool:
    k = idx
    while k + 1 < len(spans) and spans[k][2] == "|":
        k += 1
        pipe_consumer = _segment_command_word(scan[spans[k][0]:spans[k][1]])
        if _is_interpreter_word(pipe_consumer):
            return True
    targets = _pipeline_write_targets(scan, spans, idx)
    return bool(targets) and _path_executed_after(scan, spans[idx][1], targets)


def _guard_quoted_span_should_mask(scan: str, spans, quote_pos: int) -> bool:
    idx = None
    for k, (start, end, _sep) in enumerate(spans):
        if start <= quote_pos <= end:
            idx = k
            break
    if idx is None:
        return True
    segment = scan[spans[idx][0]:spans[idx][1]]
    consumer = _segment_command_word(segment)
    if consumer in _SHELL_COMMAND_WORDS:
        return False
    if _guard_segment_downstream_executed(scan, spans, idx):
        return False
    if _is_executable_arg_command(consumer):
        return _quoted_span_carries_argument_space(scan, quote_pos)
    return True


def _unquote_command_segments(text: str) -> str:
    out: list[str] = []
    spans = _shell_segment_spans(text)
    for idx, (start, end, sep) in enumerate(spans):
        segment = text[start:end]
        tokens = _segment_command_tokens(segment)
        consumer = _segment_command_word(segment)
        data_only = (
            consumer in _DATA_ARG_WORDS
            and not _guard_segment_downstream_executed(text, spans, idx)
        )
        if tokens and not data_only:
            out.append(" ".join(
                _unquote_command_token(item[2]) for item in tokens
            ))
        else:
            out.append(segment)
        out.append(sep)
    return "".join(out)


def restore_command_guard_text(command: str) -> str:
    if not command:
        return command
    masked = mask_command_guard_text(command)
    return _unquote_command_segments(masked)


def _mask_guard_quoted_spans(text: str) -> str:
    scan = mask_heredoc_bodies(text)
    spans = _shell_segment_spans(scan)
    return _mask_quoted_spans(
        text,
        lambda pos: _guard_quoted_span_should_mask(scan, spans, pos),
        mask_unclosed=False,
        skip_delimiter_quote=True,
    )


_guard_heredoc_should_mask = _heredoc_should_mask


def _mask_guard_heredoc_bodies(text: str) -> str:
    return _mask_closed_heredoc_bodies(text, _guard_heredoc_should_mask)


_mask_guard_unclosed_heredoc_tail = _mask_unclosed_heredoc_tail


def mask_command_guard_text(command: str) -> str:
    if not command:
        return command
    text = _mask_guard_unclosed_heredoc_tail(command)
    text = _mask_guard_heredoc_bodies(text)
    return _mask_guard_quoted_spans(text)


def _match_command_paren_end(text: str, open_pos: int) -> int:
    depth = 1
    i = open_pos + 1
    n = len(text)
    in_sq = False
    in_dq = False
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_sq:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _match_command_backtick_end(text: str, start: int) -> int:
    i = start + 1
    n = len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    return -1


def _extract_command_substitutions(text: str) -> list[str]:
    results: list[str] = []
    i, n = 0, len(text)
    in_dq = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            end = _quoted_span_end(text, i)
            if end == -1:
                break
            i = end + 1
            continue
        if ch == '"':
            in_dq = not in_dq
            i += 1
            continue
        if ch == "`":
            end = _match_command_backtick_end(text, i)
            if end == -1:
                i += 1
                continue
            inner = text[i + 1:end]
            if inner.strip():
                results.append(inner)
                results.extend(_extract_command_substitutions(inner))
            i = end + 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            end = _match_command_paren_end(text, i + 1)
            if end == -1:
                i += 2
                continue
            inner = text[i + 2:end]
            if inner.strip():
                results.append(inner)
                results.extend(_extract_command_substitutions(inner))
            i = end + 1
            continue
        i += 1
    return results


def _segment_command_tokens(segment: str) -> list[tuple[int, int, str]]:
    tokens: list[tuple[int, int, str]] = []
    i, n = 0, len(segment)
    while i < n:
        if segment[i] in " \t\n":
            i += 1
            continue
        start = i
        while i < n and segment[i] not in " \t\n":
            ch = segment[i]
            if ch in "'\"":
                end = _quoted_span_end(segment, i)
                if end == -1:
                    i = n
                    break
                i = end + 1
                continue
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        tokens.append((start, i, segment[start:i]))
    return tokens


def _command_token_index(tokens: list[str]) -> tuple[int, str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i].strip("'\"")
        word = tok.rsplit("/", 1)[-1].lower()
        if not word or word.isdigit() or tok.startswith("-") or (
                "=" in tok and not tok.startswith("=")):
            i += 1
            continue
        if word in _LAUNCH_WRAPPERS:
            i = _skip_wrapper_args(tokens, i + 1, word)
            continue
        return i, word
    return -1, ""


def _unquote_command_token(raw: str) -> str:
    out: list[str] = []
    quote = ""
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                out.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and raw[i + 1] in '"\\$`\n':
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = ""
            else:
                out.append(ch)
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _interpreter_payloads_in_segment(segment: str) -> list[tuple[str, str]]:
    spans = _segment_command_tokens(segment)
    if not spans:
        return []
    raws = [item[2] for item in spans]
    idx, word = _command_token_index(raws)
    if idx < 0:
        return []
    if word == "eval":
        payload = " ".join(_unquote_command_token(tok) for tok in raws[idx + 1:]).strip()
        return [("shell", payload)] if payload else []
    is_shell = word in _SHELL_COMMAND_WORDS
    if not is_shell and not _is_interpreter_word(word):
        return []
    flag_idx = _interpreter_payload_flag_index(raws, idx + 1, word)
    if flag_idx < 0 or flag_idx + 1 >= len(spans):
        return []
    payload = _unquote_command_token(raws[flag_idx + 1]).strip()
    if not payload:
        return []
    return [("shell" if is_shell else "interpreter", payload)]


def extract_command_guard_payloads(command: str) -> list[tuple[str, str]]:
    if not command:
        return []
    text = _mask_guard_unclosed_heredoc_tail(command)
    text = _mask_guard_heredoc_bodies(text)
    payloads: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, payload: str) -> None:
        item = str(payload or "").strip()
        if not item or (kind, item) in seen:
            return
        seen.add((kind, item))
        payloads.append((kind, item))

    for sub in _extract_command_substitutions(text):
        _add("shell", sub)
    for seg, _sep in _iter_shell_segments(text):
        for kind, payload in _interpreter_payloads_in_segment(seg):
            _add(kind, payload)
    return payloads


def has_interpreter_exec_primitive(text: str) -> bool:
    return bool(_INTERPRETER_EXEC_RE.search(str(text or "")))
