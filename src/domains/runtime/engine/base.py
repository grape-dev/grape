import json
from contextlib import contextmanager


class AgentRuntime:
    name = ""
    binary = ""
    text_separator = "\n"
    prompt_via_stdin = True
    _serve_port = 0

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        raise NotImplementedError

    @contextmanager
    def prepare_prompt(self, prompt: str, cwd: str):
        yield prompt

    def parse_output(self, line: str) -> dict | None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        et = event.get("type", "unknown")
        if et == "step_start":
            sid = event.get("sessionID", "")
            return {"type": "step_start", "sessionID": sid}
        elif et == "text":
            part = event.get("part", {})
            if isinstance(part, dict):
                text = part.get("text", "")
                ptype = part.get("type", "")
                if text and ptype in ("text", "reasoning"):
                    return {"type": ptype, "text": text, "sessionID": event.get("sessionID", "")}
        elif et == "reasoning":
            part = event.get("part", {})
            if isinstance(part, dict):
                text = part.get("text", "")
                if text:
                    return {"type": "reasoning", "text": text}
        elif et == "tool_use":
            part = event.get("part", {})
            if isinstance(part, dict):
                tool = part.get("tool", "")
                inp = part.get("state", {}).get("input", {})
                return {"type": "tool_use", "tool": tool, "input": inp}
        elif et == "step_finish":
            tokens = event.get("part", {}).get("tokens", {})
            return {"type": "step_finish", "tokens": tokens.get("total", 0)}
        elif et == "error":
            err = event.get("error", {}).get("data", {}).get("message", str(event))
            return {"type": "error", "message": err}
        return {"type": "other", "raw": et}

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        return {}

    def pre_exec(self, cwd: str, env: dict) -> dict:
        return {"port": 0, "proc": None, "env": env}

    # ===== [沙箱迁移 i7 漏移植恢复 2026-11-11] Protocol 默认实现 =====
    # （backend_protocol.py，子类按需 override）。此前只移植了 executor 消费端
    # （isinstance(backend, CloudBackendProvider) → backend.cloud_backend() 分叉），
    # 引擎侧供给端整段丢失——HermesRuntime 不满足 CloudBackendProvider，云沙箱
    # hermes 永远走 CLI fallback（chat -q → exit 127，VOD 沙箱任务实测）。
    # 与 i7 src/runtime/base.py 同款；hermes 的 override 见 engine/hermes.py。

    @property
    def protocol(self) -> str:
        return "ndjson"

    def cloud_backend(self) -> "object":
        return self

    def pty_wrapper_name(self) -> str | None:
        return None
