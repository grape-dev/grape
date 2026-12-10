
import os

from src.kernel.config import SKILLS_DIR

from .base import AgentRuntime

class OpencodeRuntime(AgentRuntime):
    name = "opencode"
    binary = "opencode"
    prompt_via_stdin = True

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["run", "--format", "json", "--dangerously-skip-permissions"]
        if session_id:
            args.extend(["--session", session_id])
        return args

    def pty_wrapper_name(self) -> str | None:
        return "opencode_wrapper.py"

    def pty_use_ndjson_common(self) -> bool:
        return True

    def pty_needs_stdin_payload(self) -> bool:
        return False

    def pty_prepare_env(self, env: dict, session_id: str) -> None:
        if session_id:
            env["GRAPE_TASK_SESSION"] = session_id


    def get_env(self, account: str = "", user_id: str = "") -> dict:
        env = os.environ.copy()
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        import logging

        from src.domains.runtime.engine.os_adapter import bun_cache_dir, bun_cache_fallback_dir
        cache_dir = bun_cache_dir()
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except OSError as exc:
            fallback = bun_cache_fallback_dir()
            logging.getLogger(__name__).warning(
                "bun cache dir %s unusable (%s), falling back to %s",
                cache_dir, exc, fallback,
            )
            cache_dir = fallback
            try:
                os.makedirs(cache_dir, exist_ok=True)
            except OSError:
                logging.getLogger(__name__).warning(
                    "bun cache fallback dir %s unusable, bun cache disabled", cache_dir
                )
                env.pop("BUN_RUNTIME_TRANSPILER_CACHE_PATH", None)
                env.pop("JSC_diskCachePath", None)
                return env
        env["BUN_RUNTIME_TRANSPILER_CACHE_PATH"] = cache_dir
        env["JSC_diskCachePath"] = cache_dir
        return env
