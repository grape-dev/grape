from __future__ import annotations

import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Sequence

try:
    from . import cloud_cli_obfuscation as _cloud_cli
    from . import command_text as _text
except ImportError:
    import cloud_cli_obfuscation as _cloud_cli
    import command_text as _text

SEVERITY_CRITICAL = "critical"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"

ENFORCE_DISABLED_VALUES = ("0", "false", "no", "off")
MAX_COMMAND_CHARS = 256 * 1024
MAX_COMMAND_NEST_DEPTH = 6

RM_SAFE_PATH_PREFIXES = (
    "/tmp/", "build/", "dist/", "node_modules/",
    "__pycache__/", ".cache/", "vendor/",
)


@dataclass(frozen=True)
class CommandRule:
    pattern: str
    reason: str
    severity: str
    enforce: bool = True


COMMAND_RULES: tuple[CommandRule, ...] = (
    CommandRule(r"dd\s+if=.*of=/dev/", "dd to device", SEVERITY_CRITICAL),
    CommandRule(r"mkfs\.", "format filesystem", SEVERITY_CRITICAL),
    CommandRule(r":\(\)\{.*\|.*&\};", "fork bomb", SEVERITY_CRITICAL),
    CommandRule(r"git\s+push\b[^\n;&|]*\s--force(?![\w-])", "git force push", SEVERITY_CRITICAL),
    CommandRule(r"git\s+push\b[^\n;&|]*\s-f\b", "git force push", SEVERITY_CRITICAL),
    CommandRule(r"DROP\s+TABLE", "drop table", SEVERITY_CRITICAL),
    CommandRule(r"DROP\s+DATABASE", "drop database", SEVERITY_CRITICAL),
    CommandRule(r"curl\s+.*\|\s*sh", "curl pipe shell", SEVERITY_HIGH),
    CommandRule(r"wget\s+.*\|\s*sh", "wget pipe shell", SEVERITY_HIGH),
    CommandRule(r"chmod\s+-R\s+777\s+/", "chmod root 777", SEVERITY_HIGH),
    CommandRule(r"git\s+branch.*-D\s", "git branch force delete", SEVERITY_HIGH),
    CommandRule(r"git\s+reset\s+--hard", "git reset hard", SEVERITY_HIGH),
    CommandRule(r"TRUNCATE\s+TABLE", "truncate table", SEVERITY_HIGH),
    CommandRule(r"rm\s+(?:-\S+\s+)*\.env(?!\.(?:example|sample|template)\b)",
                "rm env secret", SEVERITY_HIGH),
    CommandRule(r"rm\s+.*\.pem", "rm pem key", SEVERITY_HIGH),
    CommandRule(r"(?:^|[;&|]|&&|\|\||(?:bash|sh|zsh)\s+-c\s+)\s*(?:kubectl|helm)\s+rollback\b",
                "rollback operation", SEVERITY_MEDIUM),
    CommandRule(r"(?:^|[;&|]|&&|\|\||(?:bash|sh|zsh)\s+-c\s+)\s*git\s+revert\b",
                "git revert", SEVERITY_MEDIUM),
    CommandRule(r"close.*issue", "close issue", SEVERITY_LOW, False),
    CommandRule(r"git\s+merge.*--no-ff", "git merge no-ff", SEVERITY_LOW, False),
)

_RM_ROOT_RULE = CommandRule("rm -rf root", "rm -rf root", SEVERITY_CRITICAL)

ENFORCED_RULES: tuple[CommandRule, ...] = tuple(r for r in COMMAND_RULES if r.enforce)

CRITICAL_PATTERNS = [r.pattern for r in COMMAND_RULES if r.severity == SEVERITY_CRITICAL]
HIGH_PATTERNS = [r.pattern for r in COMMAND_RULES if r.severity == SEVERITY_HIGH]
MEDIUM_PATTERNS = [r.pattern for r in COMMAND_RULES if r.severity == SEVERITY_MEDIUM]
LOW_PATTERNS = [r.pattern for r in COMMAND_RULES if r.severity == SEVERITY_LOW]

_COMPILED_RULES = tuple((re.compile(rule.pattern, re.IGNORECASE), rule) for rule in ENFORCED_RULES)

PROTECTED_PATH_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(^|/)\.git/", "vcs-internal"),
    (r"(^|/)\.ssh/", "credential"),
    (r"(^|/)(id_rsa|id_ed25519|\.npmrc|\.pypirc|credentials\.json)$", "credential"),
    (r"^/etc/", "system"),
    (r"^/root/", "system"),
)

COMPILED_PROTECTED = tuple(
    (re.compile(pattern), kind) for pattern, kind in PROTECTED_PATH_PATTERNS
)

_ENV_EXEMPT_SUFFIXES = (".example", ".sample", ".template")

_PATH_KEYS = (
    "path", "file_path", "filePath", "target_file", "targetFile",
    "notebook_path", "notebookPath", "file", "filename",
)
_COMMAND_KEYS = ("command", "cmd", "shellCommand", "shell_command")
_WRITE_TOOL_HINTS = (
    "write", "edit", "create", "delete", "remove", "patch", "replace",
    "apply", "move", "rename", "copy", "save", "upload", "update",
)
_READ_TOOL_HINTS = (
    "read", "list", "grep", "search", "find", "glob", "view", "show",
    "get_file", "cat",
)
_WRITE_INPUT_KEYS = (
    "content", "newText", "oldText", "new_string", "old_string",
    "edits", "patch", "diff", "newTextBlock",
)


def path_enforcement_enabled() -> bool:
    raw = os.environ.get("GRAPE_COMMAND_PATH_ENFORCE", "1").strip().lower()
    return raw not in ENFORCE_DISABLED_VALUES


def _is_protected_env_file(basename: str) -> bool:
    if basename == ".env":
        return True
    if not basename.startswith(".env."):
        return False
    return not basename.endswith(_ENV_EXEMPT_SUFFIXES)


def match_protected_path(path: str) -> str:
    text = str(path or "").strip().strip("'\"")
    if not text:
        return ""
    normalized = text.replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1]
    if _is_protected_env_file(basename):
        return "env-secret"
    for regex, kind in COMPILED_PROTECTED:
        if regex.search(normalized):
            return kind
    return ""


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _rm_flags_and_targets(tokens: list[str]) -> tuple[bool, bool, list[str]]:
    has_r = False
    has_f = False
    targets: list[str] = []
    for tok in tokens:
        if tok.startswith("--"):
            lowered = tok.lower()
            if "recursive" in lowered:
                has_r = True
            if "force" in lowered:
                has_f = True
            continue
        if tok.startswith("-"):
            flags = {ch.lower() for ch in tok[1:]}
            if "r" in flags:
                has_r = True
            if "f" in flags:
                has_f = True
            continue
        targets.append(tok)
    return has_r, has_f, targets


def _rm_target_is_safe(norm: str) -> bool:
    if norm == "/":
        return False
    basename = posixpath.basename(norm)
    for safe_prefix in RM_SAFE_PATH_PREFIXES:
        if norm.startswith(safe_prefix):
            return True
        if basename == safe_prefix.rstrip("/"):
            return True
    return False


def _segment_deletes_root(segment: str) -> bool:
    tokens = _tokens(segment)
    idx, word = _text._command_word(tokens)
    if idx < 0 or word != "rm":
        return False
    has_r, has_f, targets = _rm_flags_and_targets(tokens[idx + 1:])
    if not (has_r and has_f):
        return False
    for target in targets:
        norm = posixpath.normpath(target) if target else ""
        if norm.startswith("//"):
            norm = "/" + norm.lstrip("/")
        if norm == "~" or norm.startswith("~/"):
            return True
        for home in ("$HOME", "${HOME}"):
            if norm == home or norm.startswith(home + "/"):
                return True
        if not norm.startswith("/"):
            continue
        if not _rm_target_is_safe(norm):
            return True
    return False


def is_rm_rf_root(command_text: str) -> bool:
    text = str(command_text or "")
    if not text:
        return False
    try:
        texts = _command_texts(text)
    except _CommandDepthExceeded:
        return True
    for candidate in texts:
        for segment, _sep in _text._iter_shell_segments(candidate):
            if _segment_deletes_root(segment):
                return True
    return False


_SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh"})
_DATA_PRODUCER_WORDS = frozenset({"echo", "printf", "cat"})
_PRINTF_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b",
    "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"',
}


def _match_paren_end(text: str, open_pos: int) -> int:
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


def _match_backtick_end(text: str, start: int) -> int:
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


def _extract_substitutions(text: str) -> list[str]:
    results: list[str] = []
    i, n = 0, len(text)
    in_dq = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            end = _text._quoted_span_end(text, i)
            if end == -1:
                break
            i = end + 1
            continue
        if ch == '"':
            in_dq = not in_dq
            i += 1
            continue
        if ch == "`":
            end = _match_backtick_end(text, i)
            if end == -1:
                i += 1
                continue
            inner = text[i + 1:end]
            if inner.strip():
                results.append(inner)
                results.extend(_extract_substitutions(inner))
            i = end + 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            end = _match_paren_end(text, i + 1)
            if end == -1:
                i += 2
                continue
            inner = text[i + 2:end]
            if inner.strip():
                results.append(inner)
                results.extend(_extract_substitutions(inner))
            i = end + 1
            continue
        i += 1
    return results


def _decode_printf_escapes(text: str) -> str:
    return re.sub(
        r"\\(.)",
        lambda m: _PRINTF_ESCAPES.get(m.group(1), m.group(1)),
        text,
    )


def _pipeline_data_payloads(spans, idx: int) -> list[str]:
    payloads: list[str] = []
    k = idx
    while k > 0 and spans[k - 1][1] == "|":
        k -= 1
        tokens = _tokens(spans[k][0])
        cmd_idx, word = _text._command_word(tokens)
        if cmd_idx < 0 or word not in _DATA_PRODUCER_WORDS or word == "cat":
            continue
        payload = " ".join(tokens[cmd_idx + 1:])
        if word == "printf":
            payload = _decode_printf_escapes(payload)
        if payload.strip():
            payloads.append(payload)
    return payloads


class _CommandDepthExceeded(Exception):
    pass


def _direct_nested_payloads(command_text: str) -> list[str]:
    direct: list[str] = []
    source = _text.mask_heredoc_bodies(command_text)
    for sub in _extract_substitutions(source):
        direct.append(sub)
    spans = list(_text._iter_shell_segments(source))
    for idx, (segment, _sep) in enumerate(spans):
        tokens = _tokens(segment)
        cmd_idx, word = _text._command_word(tokens)
        if cmd_idx < 0:
            continue
        if word == "eval":
            payload = " ".join(tokens[cmd_idx + 1:])
            if payload.strip():
                direct.append(payload)
            continue
        payload = _text.interpreter_payload(tokens[cmd_idx:], word)
        if payload:
            if word in _SHELL_INTERPRETERS or _text._has_python_exec_primitive(payload):
                direct.append(payload)
                if _text._has_python_exec_primitive(payload):
                    direct.extend(_text._quote_inner_literals(payload))
            continue
        if word in _SHELL_INTERPRETERS:
            direct.extend(_pipeline_data_payloads(spans, idx))
    return direct


def _command_texts(command_text: str, _depth: int = 0) -> list[str]:
    texts = [command_text]
    direct = _direct_nested_payloads(command_text)
    if _depth >= MAX_COMMAND_NEST_DEPTH:
        if direct:
            raise _CommandDepthExceeded("nested command depth exceeded")
        return texts
    for candidate in direct:
        if not candidate or candidate in texts:
            continue
        texts.append(candidate)
        for nested in _command_texts(candidate, _depth + 1):
            if nested not in texts:
                texts.append(nested)
    return texts


def _match_text(text: str) -> CommandRule | None:
    masked = _text.mask_command_payload(text)
    if is_rm_rf_root(masked):
        return _RM_ROOT_RULE
    for regex, rule in _COMPILED_RULES:
        if regex.search(masked):
            return rule
    return None


def match_command(command_text: str) -> CommandRule | None:
    text = str(command_text or "")
    if not text:
        return None
    try:
        candidates = _command_texts(text)
    except _CommandDepthExceeded:
        return CommandRule("nested-depth", "nested command depth exceeded", SEVERITY_HIGH)
    for candidate in candidates:
        rule = _match_text(candidate)
        if rule is not None:
            return rule
    return None


def evaluate_command(command_text: str) -> dict:
    text = str(command_text or "")
    if not text:
        return {"decision": "allow", "reason": "", "severity": ""}
    rule = match_command(text)
    if rule is not None:
        return {"decision": "deny", "reason": rule.reason, "severity": rule.severity}
    obfuscated = _cloud_cli.deny_reason(text)
    if obfuscated:
        return {"decision": "deny", "reason": obfuscated, "severity": ""}
    return {"decision": "allow", "reason": "", "severity": ""}


def evaluate_write_paths(command: str, explicit_paths: Sequence[str] = ()) -> dict:
    info = {"targets": [], "protected": [], "skipped": False}
    if command and not isinstance(command, str):
        return info
    targets: list[str] = []
    if command and len(command) > MAX_COMMAND_CHARS:
        info["skipped"] = True
    elif command:
        for target in _text.extract_command_write_targets(
                command, is_sensitive=match_protected_path):
            if target not in targets:
                targets.append(target)
    for path in explicit_paths or ():
        item = str(path or "").strip().strip("'\"")
        if item and item not in targets:
            targets.append(item)
    info["targets"] = targets
    for path in targets:
        kind = match_protected_path(path)
        if kind:
            info["protected"].append((path, kind))
    return info


def evaluate_action(command: str, paths: Sequence[str] = ()) -> dict:
    verdict = evaluate_command(command)
    result = {
        "decision": verdict["decision"],
        "reason": verdict["reason"],
        "severity": verdict["severity"],
        "command": str(command or ""),
        "protected": [],
    }
    if result["decision"] == "deny":
        return result
    if not path_enforcement_enabled():
        return result
    evaluated = evaluate_write_paths(command, paths)
    if evaluated["skipped"]:
        result["decision"] = "deny"
        result["reason"] = "command too long to verify write paths"
        result["severity"] = SEVERITY_HIGH
        result["protected"] = evaluated["protected"]
        return result
    if evaluated["protected"]:
        path, kind = evaluated["protected"][0]
        result["decision"] = "deny"
        result["reason"] = f"protected path write: {path} ({kind})"
        result["severity"] = SEVERITY_HIGH
        result["protected"] = evaluated["protected"]
    return result


def extract_paths_from_input(raw_input, title: str = "") -> list[str]:
    paths: list[str] = []

    def _add(value) -> None:
        if isinstance(value, (list, tuple)):
            for item in value:
                _add(item)
            return
        if isinstance(value, str):
            item = value.strip().strip("'\"")
            if item and item not in paths:
                paths.append(item)

    if isinstance(raw_input, dict):
        for key in _PATH_KEYS:
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                _add(value)
            elif isinstance(value, (list, tuple)):
                _add(value)
        for key in ("edits", "files", "file_paths", "paths"):
            value = raw_input.get(key)
            if isinstance(value, list):
                for entry in value:
                    if isinstance(entry, dict):
                        for k in _PATH_KEYS:
                            _add(entry.get(k))
                    else:
                        _add(entry)
    return paths


def tool_writes_paths(tool_name: str = "", title: str = "", raw_input=None) -> bool:
    text = f"{tool_name or ''} {title or ''}".lower()
    if any(hint in text for hint in _WRITE_TOOL_HINTS):
        return True
    if isinstance(raw_input, dict) and any(key in raw_input for key in _WRITE_INPUT_KEYS):
        return True
    if any(hint in text for hint in _READ_TOOL_HINTS):
        return False
    return True


def extract_command_from_input(raw_input, title: str = "") -> str:
    if isinstance(raw_input, str):
        text = raw_input.strip()
        if text:
            return text
    if isinstance(raw_input, dict):
        for key in _COMMAND_KEYS:
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, (list, tuple)) and value:
                return " ".join(str(v) for v in value)
    text_title = str(title or "").strip()
    if text_title.startswith("$ "):
        return text_title[2:].strip()
    return ""


def extract_action_context(raw_input, title: str = "", tool_name: str = "",
                           extra_paths: Sequence[str] = ()) -> tuple[str, list[str]]:
    command = extract_command_from_input(raw_input, title)
    paths = extract_paths_from_input(raw_input, title) if tool_writes_paths(
        tool_name, title, raw_input) else []
    for path in extra_paths or ():
        item = str(path or "").strip().strip("'\"")
        if item and item not in paths:
            paths.append(item)
    if command:
        for target in _text.extract_command_write_targets(command):
            if target not in paths:
                paths.append(target)
    return command, paths


def extract_permission_context(params: dict) -> tuple[str, list[str]]:
    params = params if isinstance(params, dict) else {}
    tool_call = params.get("toolCall") or params.get("tool_call") or {}
    if not isinstance(tool_call, dict):
        tool_call = {}
    raw_input = tool_call.get("rawInput") or tool_call.get("input")
    if raw_input is None:
        raw_input = params.get("rawInput") or params.get("input") or params.get("command") or ""
    title = tool_call.get("title", "") or params.get("title", "")
    tool_name = tool_call.get("name", "") or tool_call.get("tool", "") or params.get("tool", "")
    extra: list[str] = []
    if tool_writes_paths(tool_name, title, raw_input):
        for key in ("path", "file_path", "filePath"):
            value = params.get(key)
            if isinstance(value, str) and value.strip():
                extra.append(value)
    return extract_action_context(raw_input, title, tool_name, extra)


def select_permission_outcome(options, allow: bool) -> dict:
    entries = [opt for opt in (options or ()) if isinstance(opt, dict)]
    if not allow:
        for opt in entries:
            if opt.get("kind", "") in ("reject_once", "reject_always"):
                return {"outcome": "selected", "optionId": opt.get("optionId", "")}
        return {"outcome": "cancelled"}
    for opt in entries:
        if opt.get("kind", "") == "allow_once":
            return {"outcome": "selected", "optionId": opt.get("optionId", "")}
        if opt.get("kind", "") == "allow_always" and opt.get("optionId") in (
                "allow_session", "approve_for_session"):
            return {"outcome": "selected", "optionId": opt.get("optionId", "")}
    for opt in entries:
        if opt.get("kind", "") in ("allow_once", "allow_always"):
            return {"outcome": "selected", "optionId": opt.get("optionId", "")}
    return {"outcome": "selected", "optionId": ""}


def evaluate_permission_request(params: dict) -> dict:
    command, paths = extract_permission_context(params)
    return evaluate_action(command, paths)
