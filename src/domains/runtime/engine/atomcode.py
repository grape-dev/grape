import functools
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager

from .base import AgentRuntime
from .finish_reason_terms import FINISH_PROVIDER_EMPTY_RESPONSE
from .provider_check import extract_upstream_error_details, is_empty_provider_response
from .session_tmpdir import ENV_STANDARD_TMP_KEYS


@functools.lru_cache(maxsize=4)
def cli_help_text(binary: str = "atomcode") -> str:
    try:
        proc = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=15,
            stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception:
        return ""


ENV_TMPDIR_KEYS = ("TASK_TMPDIR", "SESSION_DIR", *ENV_STANDARD_TMP_KEYS)


def _is_within(child: str, parent: str) -> bool:
    if not child or not parent:
        return False
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except (ValueError, OSError):
        return False


def fence_safe_tmpdir(env: dict, cwd: str) -> str:
    if not isinstance(env, dict) or not cwd or not os.path.isdir(cwd):
        return ""
    declared = next((str(env.get(k) or "").strip() for k in ENV_TMPDIR_KEYS
                     if str(env.get(k) or "").strip()), "")
    if declared and _is_within(declared, cwd):
        return os.path.realpath(declared)
    target = os.path.join(os.path.abspath(cwd), AtomCodeRuntime.WORKSPACE_TMPDIR_NAME)
    try:
        os.makedirs(target, exist_ok=True)
        probe = os.path.join(target, f".grape-write-probe-{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
    except Exception:
        return ""
    for key in ENV_TMPDIR_KEYS:
        env[key] = target
    env["GRAPE_ATOMCODE_TMPDIR_MAPPED"] = "1"
    if declared:
        env["GRAPE_ATOMCODE_TMPDIR_ORIGINAL"] = declared
    return target


class AtomCodeRuntime(AgentRuntime):
    name = "atomcode"
    binary = "atomcode"
    prompt_via_stdin = False
    text_separator = ""

    WORKSPACE_TMPDIR_NAME = ".tmp"

    def prepare_env(self, env: dict, cwd: str = "") -> "str | None":
        safe = fence_safe_tmpdir(env, cwd)
        return safe or None

    @contextmanager
    def prepare_prompt(self, prompt: str, cwd: str):
        fd, path = tempfile.mkstemp(prefix="grape-atomcode-", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(prompt)
            yield path
        finally:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["--prompt-file", prompt]
        _help = cli_help_text(self.binary)
        if not _help or "--output-format" in _help:
            args.extend(["--output-format", "jsonl"])
        if not _help or "--dangerously-skip-permissions" in _help:
            args.append("--dangerously-skip-permissions")
        if session_id:
            args.extend(["--resume", session_id])
        return args

    def parse_output(self, line: str) -> dict | None:
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get("type", "unknown")
        if kind == "run.started":
            if event.get("schema_version") != 1:
                return {"type": "error", "message": "Unsupported AtomCode JSONL schema version"}
            return {"type": "step_start", "sessionID": event.get("session_id") or ""}
        if kind in ("message.delta", "reasoning.delta"):
            text = event.get("text")
            if not isinstance(text, str) or not text:
                return None
            return {"type": "text" if kind == "message.delta" else "reasoning", "text": text}
        if kind == "tool.started":
            arguments = event.get("arguments", "{}")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {"raw": arguments}
            if not isinstance(arguments, dict):
                arguments = {"raw": arguments}
            return {"type": "tool_use", "tool": event.get("name", ""), "input": arguments}
        if kind == "tool.completed":
            content = event.get("content") or ""
            return {"type": "tool_result", "text": ("Error: " if event.get("is_error") else "") + str(content)}
        if kind == "usage":
            usage = split_usage(event)
            return {"type": "step_finish", "tokens": usage["input"] + usage["output"] + usage["cache_read"],
                    "usage": usage}
        if kind in ("error", "run.failed"):
            message = str(event.get("message") or kind)
            out = {"type": "error", "message": message,
                   "terminal": kind == "run.failed"}
            out.update(extract_upstream_error_details(message))
            kind_tag = self._classify_provider_empty(event, message, structured=False)
            if kind_tag:
                out.update(error_kind=kind_tag, retriable=True)
            return out
        if kind == "turn.completed":
            stop_reason = str(event.get("stop_reason") or "")
            if event.get("exit_code") != 0 or event.get("snapshot_error"):
                # Issue #6236：循环守卫/无进展是可恢复的「模型自陷」，不置 terminal，
                # 交由 transient_retry 走 attempts/退避/写副作用证据闸门 requeue；
                # 真实执行错误（含 snapshot_error）维持既有的 terminal 语义。
                from .transient_retry import is_recoverable_stop_reason_value
                recoverable = (not event.get("snapshot_error")
                               and is_recoverable_stop_reason_value(stop_reason))
                message = str(event.get("snapshot_error") or
                              f"AtomCode turn failed: {stop_reason} "
                              f"(exit={event.get('exit_code')})")
                out = {"type": "error", "terminal": not recoverable,
                       "recoverable": recoverable, "stop_reason": stop_reason,
                       "message": message, "usage_total": split_usage(event)}
                out.update(extract_upstream_error_details(message))
                kind_tag = self._classify_provider_empty(event, message)
                if kind_tag:
                    out.update(error_kind=kind_tag, retriable=True)
                return out
            return {"type": "other", "raw": kind, "terminal": True,
                    "usage_total": split_usage(event)}
        return {"type": "other", "raw": kind}

    @staticmethod
    def _classify_provider_empty(event: dict, message: str,
                                 structured: bool = True) -> str:
        if structured and \
                str(event.get("stop_reason") or "").strip().lower() != "providererror":
            return ""
        raw = " ".join(str(event.get(k) or "") for k in (
            "snapshot_error", "message", "error", "reason"))
        return (FINISH_PROVIDER_EMPTY_RESPONSE
                if is_empty_provider_response(raw + " " + message) else "")

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        from src.kernel.config import SKILLS_DIR
        return {**os.environ, "DEVOPS_SKILLS_DIR": SKILLS_DIR}


def split_usage(event: dict) -> dict:
    def number(key):
        try:
            return max(0, int(event.get(key) or 0))
        except (ValueError, TypeError):
            return 0
    prompt = number("prompt_tokens")
    cached = min(prompt, number("cached_tokens"))
    return {"input": prompt - cached, "output": number("completion_tokens"),
            "cache_read": cached}
