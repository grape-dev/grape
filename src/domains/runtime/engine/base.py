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


    @property
    def protocol(self) -> str:
        return "ndjson"

    def cloud_backend(self) -> "object":
        return self

    def pty_wrapper_name(self) -> str | None:
        return None
