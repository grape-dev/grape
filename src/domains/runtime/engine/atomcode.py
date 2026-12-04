"""Rust-based AtomCode CLI: prompt files and schema-v1 headless JSONL."""
import functools
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager

from .base import AgentRuntime


@functools.lru_cache(maxsize=4)
def cli_help_text(binary: str = "atomcode") -> str:
    """Return `atomcode --help` output, or "" when the CLI cannot be probed.

    Issue #3511: CLI 版本间参数集不同（5.0.4 没有 `--output-format`，多了会
    `error: unexpected argument` → exit=2，任务全灭）。可选参数一律按 help
    能力探测决定，探测失败（CLI 缺失/超时）返回空串表示「不知道」——调用方
    此时保持既有参数不变，避免把老环境改坏。
    """
    try:
        proc = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=15,
            stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception:  # noqa: BLE001 - 探测失败只是没有能力信息
        return ""


ENV_TMPDIR_KEYS = ("TASK_TMPDIR", "SESSION_DIR")


def _is_within(child: str, parent: str) -> bool:
    """路径 child 是否位于 parent 之内（含真实路径解析，跨平台大小写归一）。"""
    if not child or not parent:
        return False
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except (ValueError, OSError):
        return False


def fence_safe_tmpdir(env: dict, cwd: str) -> str:
    """Issue #6034：把会话临时目录收敛到 atomcode fs world 的可写根内。

    atomcode headless 的 fs world 以 cwd 为可写根；平台注入的
    TASK_TMPDIR/SESSION_DIR 指向 `<worker 临时根>/opencode/<task>`（工位之外）
    → write_file 报 `outside the world's root`。

    处理规则（仅这两把会话临时目录键，不放宽任意路径）：
    - 未声明 → 补 `<cwd>/.tmp`（会话唯一目录语义由任务级 cwd 提供）；
    - 已声明且在 cwd 内 → 原样保留；
    - 已声明且在 cwd 外 → 改写为 `<cwd>/.tmp`，原值留存
      `GRAPE_ATOMCODE_TMPDIR_ORIGINAL` 供审计。
    目录创建/可写探测失败 → 不改 env、返回 ""（fail-open 回旧行为）。
    """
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
    text_separator = ""  # message.delta contains fragments, not complete messages

    # Issue #6034：atomcode 的 fs world 以 cwd（工位）为可写根，平台注入的
    # TASK_TMPDIR（/tmp/opencode/<task>）在根之外 → write_file 报
    # `outside the world's root`。把会话临时目录映射进工位受控子目录，
    # 不放宽 fence 边界（工位外非临时路径仍拒绝）。
    WORKSPACE_TMPDIR_NAME = ".tmp"

    def prepare_env(self, env: dict, cwd: str = "") -> "str | None":
        """headless 收尾钩子：把会话临时目录收敛到工作区内 `.tmp`。

        平台注入的 TASK_TMPDIR/SESSION_DIR 落在 worker 临时根（/tmp/opencode/*），
        而 atomcode 的 fs world 只认 cwd 为可写根。此处把它们改写到
        `<cwd>/.tmp`（交付时由 .gitignore 排除），语义不变、不改上游 fence。

        只在 cwd 是真实目录时生效；目录创建/可写探测失败则保持原值（fail-open
        回旧行为，绝不因适配层故障阻断任务）。返回映射后的**目录**路径（不是
        凭据文件；收尾清理按目录跳过，见 executor._cleanup_session_auth_file），
        未映射返回 None。
        """
        safe = fence_safe_tmpdir(env, cwd)
        return safe or None

    @contextmanager
    def prepare_prompt(self, prompt: str, cwd: str):
        # Keep prompts outside the checkout so an agent's git add cannot commit
        # them. The executor mounts this one file read-only when using bwrap.
        # Close before launch for Windows readers; mkstemp creates a private file.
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
        """prompt is the file path yielded by prepare_prompt, never prompt text."""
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
            usage = self._split_usage(event)
            return {"type": "step_finish", "tokens": usage["input"] + usage["output"] + usage["cache_read"],
                    "usage": usage}
        if kind in ("error", "run.failed"):
            return {"type": "error", "message": str(event.get("message") or kind),
                    "terminal": kind == "run.failed"}
        if kind == "turn.completed":
            if event.get("exit_code") != 0 or event.get("snapshot_error"):
                return {"type": "error", "terminal": True, "message": str(event.get("snapshot_error") or
                        f"AtomCode turn failed: {event.get('stop_reason')} (exit={event.get('exit_code')})"),
                        "usage_total": self._split_usage(event)}
            # Totals repeat usage events; do not count them twice.
            # usage_total 仅作兜底：每轮 usage 事件缺失时才计入（如进程被提前终止）。
            return {"type": "other", "raw": kind, "terminal": True,
                    "usage_total": self._split_usage(event)}
        return {"type": "other", "raw": kind}

    @staticmethod
    def _split_usage(event: dict) -> dict:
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

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        from src.kernel.config import SKILLS_DIR
        return {**os.environ, "DEVOPS_SKILLS_DIR": SKILLS_DIR}
