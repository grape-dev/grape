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
    # 对齐 codex / issue #351：prompt 经 stdin 传入（dsh headless "-" 从 stdin 读任务），
    # 规避 Windows cmd 壳把 argv 中的换行当作命令分隔符截断多行提示词。
    prompt_via_stdin = True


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
                    # 保留 code：MISSING_CREDENTIAL / 认证失败等，供平台侧归因（D2）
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
                # emitter 约定：input 解析失败时保留原始字符串 → 包一层，避免消费端按 dict 取键报错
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

        # ── final：与最后一个 text 事件内容重复（实测两者皆为最终答案）→ 不再作为 text 投喂 ──
        if et == "final":
            return {"type": "other", "raw": "final"}

        # ── 框架/提供方级错误 ──
        if et == "error":
            err = event.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or json.dumps(err, ensure_ascii=False)
                out = {"type": "error", "message": str(msg)}
                if err.get("code"):
                    out["code"] = err["code"]
                return out
            return {"type": "error", "message": str(event.get("message") or event)}

        # ── 独立 usage 事件（实现里有此分支，未在实测流中出现）──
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

    def prepare_env(self, env: dict, cwd: str = "") -> "str | None":
        sess_tok = env.get("GRAPE_SESSION_TOKEN", "")
        if not sess_tok:
            return None
        auth_path = None
        auth_file_created = False
        try:
            if cwd:
                os.makedirs(cwd, exist_ok=True)
                try:
                    _excl = subprocess.run(
                        ["git", "-C", cwd, "rev-parse", "--git-path", "info/exclude"],
                        capture_output=True, text=True, timeout=5,
                    )
                    _excl_path = (_excl.stdout or "").strip()
                    if _excl_path:
                        if not os.path.isabs(_excl_path):
                            _excl_path = os.path.join(cwd, _excl_path)
                        os.makedirs(os.path.dirname(_excl_path), exist_ok=True)
                        _pat = ".grape-sess-*.tok"
                        _exists = False
                        if os.path.isfile(_excl_path):
                            with open(_excl_path, encoding="utf-8") as _ef:
                                _exists = _pat in _ef.read().splitlines()
                        if not _exists:
                            with open(_excl_path, "a", encoding="utf-8") as _ef:
                                _ef.write(f"\n{_pat}\n")
                    else:
                        log.warning(
                            "prepare_env: git-path info/exclude returned empty for cwd=%s "
                            "(exclude not registered, token residue risk on crash)", cwd)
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
                fd, auth_path = tempfile.mkstemp(prefix="grape-sess-", suffix=".tok")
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
