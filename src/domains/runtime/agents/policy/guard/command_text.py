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
_INTERPRETER_WORDS = frozenset({
    "sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh",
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


def _mask_quoted_spans(text: str) -> str:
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
