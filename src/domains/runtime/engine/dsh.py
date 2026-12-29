import json
import logging
import os
import secrets
import subprocess
import tempfile

from .base import AgentRuntime

log = logging.getLogger(__name__)


class DshRuntime(AgentRuntime):
    name = "dsh"
    binary = "dsh"
    prompt_via_stdin = True
    scrubs_parent_env = True
    auth_file_channel = True
    # Issue #7464：dsh 的 bash 工具按 /KEY|PASSWORD|SECRET|TOKEN/i 清洗父 env，命中
    # 正则的场景自定义变量留在父 env 等于静默丢失。自报任务级 env 文件通道，由
    # executor 分离敏感键、prepare_env 落 0600 文件并经 GRAPE_TASK_ENV_FILE 下发。
    task_env_file_channel = True

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["headless", "--json"]
        if session_id:
            args += ["--session-id", session_id]
        if prompt:
            args.append("-")
        return args


    def parse_output(self, line: str) -> dict | None:
        if not line or not line.strip():
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None

        et = event.get("type", "")

        if et == "session":
            return {"type": "step_start", "sessionID": event.get("sessionId", "")}

        if et == "status":
            phase = event.get("phase", "")
            if phase == "step_end":
                return self._step_finish(event.get("usage"))
            if phase == "turn_end":
                reason = event.get("reason") or {}
                if isinstance(reason, dict) and reason.get("kind") == "error":
                    err = reason.get("error") or {}
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    out = {"type": "error", "message": msg or str(reason)}
                    if isinstance(err, dict) and err.get("code"):
                        out["code"] = err["code"]
                    return out
                return {"type": "other", "raw": f"status:{phase}"}
            return {"type": "other", "raw": f"status:{phase or 'unknown'}"}

        if et == "thinking":
            text = event.get("text", "")
            return {"type": "reasoning", "text": str(text)} if text else None

        if et == "text":
            text = event.get("text", "")
            return {"type": "text", "text": str(text), "sessionID": ""} if text else None

        if et == "tool_call":
            inp = event.get("input")
            if not isinstance(inp, dict):
                inp = {"raw": inp} if inp is not None else {}
            return {"type": "tool_use", "tool": event.get("tool", ""),
                    "input": inp, "sessionID": ""}

        if et == "tool_result":
            result = event.get("result", "")
            if not isinstance(result, str):
                result = json.dumps(result, ensure_ascii=False) if result is not None else ""
            status = event.get("status", "")
            text = result if status != "error" else f"Error: {result}"
            return {"type": "tool_result", "text": text, "sessionID": ""}

        if et == "final":
            return {"type": "other", "raw": "final"}

        if et == "error":
            err = event.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or json.dumps(err, ensure_ascii=False)
                out = {"type": "error", "message": str(msg)}
                if err.get("code"):
                    out["code"] = err["code"]
                return out
            return {"type": "error", "message": str(event.get("message") or event)}

        if et == "usage":
            return self._step_finish(event.get("usage") or event)

        return {"type": "other", "raw": et or "unknown"}

    @staticmethod
    def _step_finish(usage: object) -> dict:
        if not isinstance(usage, dict):
            return {"type": "step_finish", "tokens": 0}

        def _n(key: str) -> int:
            try:
                return int(usage.get(key, 0) or 0)
            except (TypeError, ValueError):
                return 0

        total = _n("totalTokens")
        if not total:
            total = _n("inputTokens") + _n("outputTokens")
        return {
            "type": "step_finish",
            "tokens": total,
            "usage": {
                "input": _n("inputTokens"),
                "output": _n("outputTokens"),
                "reasoning": _n("reasoningTokens"),
                "cache_read": _n("cacheReadTokens"),
            },
        }


    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        return env

    def prepare_env(self, env: dict, cwd: str = "",
                    task_env: "dict | None" = None) -> "str | None":
        # Issue #7464：先接任务级 env 文件通道（命中清洗正则的自定义变量落 0600 文件），
        # 再处理会话凭据——两者是独立通道，无会话 token 时也必须下发任务变量。
        if task_env or env.get("TASK_TMPDIR") or env.get("SESSION_DIR"):
            try:
                from src.domains.runtime.engine.task_env_file import apply_task_env_channel
                apply_task_env_channel(env, cwd, task_env or {})
            except Exception as _texc:  # noqa: BLE001 - 通道失败不阻断任务，但必须留痕
                log.warning("prepare_env: task env file channel failed for cwd=%s: %s "
                            "(fallback to env)", cwd, _texc)
                env.update(task_env or {})

        sess_tok = env.get("GRAPE_SESSION_TOKEN", "")
        if not sess_tok:
            return None
        auth_path = None
        auth_file_created = False
        try:
            if cwd:
                os.makedirs(cwd, exist_ok=True)
                try:
                    from src.domains.runtime.engine.task_env_file import register_git_exclude
                    if not register_git_exclude(cwd, [".grape-sess-*.tok"]):
                        log.warning(
                            "prepare_env: .git/info/exclude not registered for cwd=%s "
                            "(token residue risk on crash)", cwd)
                except Exception as _exc:
                    log.warning(
                        "prepare_env: failed to register .git/info/exclude for cwd=%s: %s "
                        "(token residue risk on crash)", cwd, _exc)

                auth_path = os.path.join(cwd, f".grape-sess-{secrets.token_hex(4)}.tok")
                fd = os.open(auth_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                auth_file_created = True
                try:
                    os.write(fd, sess_tok.encode("utf-8"))
                finally:
                    os.close(fd)
            else:
                log.warning(
                    "prepare_env: cwd is empty; falling back to host temp file "
                    "(may be invisible inside bwrap sandbox)")
                fd, auth_path = tempfile.mkstemp(prefix=".grape-sess-", suffix=".tok")
                auth_file_created = True
                try:
                    os.write(fd, sess_tok.encode("utf-8"))
                finally:
                    os.close(fd)
                os.chmod(auth_path, 0o600)
            env["GRAPE_AUTH_FILE"] = auth_path
            return auth_path
        except Exception as _exc:
            if auth_file_created and auth_path:
                try:
                    os.unlink(auth_path)
                except OSError:
                    pass
            log.warning("prepare_env: failed to create token file for cwd=%s: %s "
                        "(fallback to env token)", cwd or "<empty>", _exc)
            return None
