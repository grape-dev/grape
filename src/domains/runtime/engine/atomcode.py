import functools
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager

from .base import AgentRuntime
from .finish_reason_terms import FINISH_PROVIDER_EMPTY_RESPONSE
from .provider_check import is_empty_provider_response
from .session_tmpdir import ENV_STANDARD_TMP_KEYS


@functools.lru_cache(maxsize=4)
def cli_help_text(binary: str = "atomcode") -> str:
    try:
        proc = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=15,
            stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception:  # noqa: BLE001 - 探测失败只是没有能力信息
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
    except Exception:  # noqa: BLE001 - 适配层失败不阻断任务，保持原 env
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
        # 能力探测：help 里没有的开关绝不传（AtomCode 5.0.4 收到
        # --output-format 直接 `error: unexpected argument` → exit=2，任务全灭）。
        # _help 为空 = 探测不到，保持历史参数不变（既不放宽也不收紧）。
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
            kind_tag = self._classify_provider_empty(event, message, structured=False)
            if kind_tag:
                out.update(error_kind=kind_tag, retriable=True)
            return out
        if kind == "turn.completed":
            if event.get("exit_code") != 0 or event.get("snapshot_error"):
                message = str(event.get("snapshot_error") or
                              f"AtomCode turn failed: {event.get('stop_reason')} "
                              f"(exit={event.get('exit_code')})")
                out = {"type": "error", "terminal": True, "message": message,
                       "usage_total": split_usage(event)}
                kind_tag = self._classify_provider_empty(event, message)
                if kind_tag:
                    out.update(error_kind=kind_tag, retriable=True)
                return out
            # Totals repeat usage events; do not count them twice.
            # usage_total 仅作兜底：每轮 usage 事件缺失时才计入（如进程被提前终止）。
            return {"type": "other", "raw": kind, "terminal": True,
                    "usage_total": split_usage(event)}
        return {"type": "other", "raw": kind}

    @staticmethod
    def _classify_provider_empty(event: dict, message: str,
                                 structured: bool = True) -> str:
        """识别 provider 返回空内容（no content / no tool calls）的整轮失败。

        返回 ``"provider_empty_response"`` 表示可重试失败分类，否则空串。
        ``structured=True``（``turn.completed``）要求引擎同时自报
        ``stop_reason=ProviderError``（exit=1）与空内容指纹——两项同在场才是空响应
        判据；ProviderError 本身不等于空响应（上下文超限等非空失败同样报
        ProviderError），指纹单独出现也不足以归类（业务文本可能讨论空响应）。
        ``structured=False``（流式 ``error``/``run.failed`` 事件）本身即引擎的结构化
        错误事件，按该事件的空内容指纹归类。
        """
        if structured and \
                str(event.get("stop_reason") or "").strip().lower() != "providererror":
            return ""
        raw = " ".join(str(event.get(k) or "") for k in (
            "snapshot_error", "message", "error", "reason"))
        return (FINISH_PROVIDER_EMPTY_RESPONSE
                if is_empty_provider_response(raw + " " + message) else "")

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        """子进程环境基线：全量 os.environ + 技能目录。

        base.AgentRuntime.get_env 返回 {}——本类不提供时 atomcode 子进程
        以空环境启动，HOME/PATH 与 DEVOPS_SKILLS_DIR 全部丢失。
        """
        from src.kernel.config import SKILLS_DIR
        return {**os.environ, "DEVOPS_SKILLS_DIR": SKILLS_DIR}


def split_usage(event: dict) -> dict:
    """把 atomcode 的 token 字段拆成看板口径（input/output/cache_read）。

    kernel 契约：prompt 是总输入，cached 是其中的缓存命中子集——两者不可相加。
    """
    def number(key):
        try:
            return max(0, int(event.get(key) or 0))
        except (ValueError, TypeError):
            return 0
    prompt = number("prompt_tokens")
    cached = min(prompt, number("cached_tokens"))
    return {"input": prompt - cached, "output": number("completion_tokens"),
            "cache_read": cached}
