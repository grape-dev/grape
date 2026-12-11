import json
import os

from .base import AgentRuntime


class CodexRuntime(AgentRuntime):
    name = "codex"
    binary = "codex"
    # issue #351: prompt 经 stdin 传入（codex exec 以 "-" 为位置参数时从 stdin 读取），
    # 规避 Windows .cmd 壳把 argv 中的换行符当作命令分隔符截断多行提示词。
    prompt_via_stdin = True

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["exec", "--json", "--sandbox", "danger-full-access", "--skip-git-repo-check"]
        if prompt:
            args.append("-")
        return args

    def parse_output(self, line: str) -> dict | None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None

        et = event.get("type", "")

        if et == "thread.started":
            thread_id = event.get("thread_id", "")
            return {"type": "step_start", "sessionID": thread_id}

        if et == "turn.started":
            return {"type": "step_start", "sessionID": ""}

        if et == "turn.completed":
            usage = event.get("usage", {}) or {}
            total = (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                     + usage.get("reasoning_output_tokens", 0))
            split = {
                "input": int(usage.get("input_tokens", 0) or 0),
                "output": int(usage.get("output_tokens", 0) or 0),
                "reasoning": int(usage.get("reasoning_output_tokens", 0) or 0),
                "cache_read": int(usage.get("cached_input_tokens", 0) or 0),
            }
            return {"type": "step_finish", "tokens": total, "usage": split}

        if et == "turn.failed":
            err = event.get("error", {}).get("message", str(event))
            return {"type": "error", "message": err}

        if et == "error":
            msg = event.get("message", str(event))
            return {"type": "error", "message": msg}

        if et in ("item.started", "item.updated", "item.completed"):
            item = event.get("item", {}) or {}
            return self._parse_item(item, et)

        return {"type": "other", "raw": et}

    def _parse_item(self, item: dict, event_type: str) -> dict | None:
        item_type = item.get("type", "")
        is_completed = event_type == "item.completed"

        if item_type == "agent_message":
            text = item.get("text", "")
            if text:
                return {"type": "text", "text": text, "sessionID": ""}
            return None

        if item_type == "reasoning":
            text = item.get("text", "")
            if text:
                return {"type": "reasoning", "text": text, "sessionID": ""}
            return None

        if item_type == "command_execution":
            command = item.get("command", "")
            if is_completed:
                output = item.get("aggregated_output", "")
                exit_code = item.get("exit_code")
                text = output
                if exit_code is not None:
                    text = f"{output}\n[exit_code={exit_code}]" if output else f"[exit_code={exit_code}]"
                return {"type": "tool_result", "text": text, "sessionID": ""}
            if command:
                return {"type": "tool_use", "tool": "shell",
                        "input": {"command": command}, "sessionID": ""}
            return None

        if item_type == "mcp_tool_call":
            tool_name = item.get("tool", "")
            server = item.get("server", "")
            arguments = item.get("arguments", {}) or {}
            if is_completed:
                result = item.get("result", {}) or {}
                error = item.get("error", {}) or {}
                if error and error.get("message"):
                    return {"type": "tool_result",
                            "text": f"Error: {error['message']}", "sessionID": ""}
                content = result.get("content", [])
                if isinstance(content, list) and content:
                    parts = []
                    for c in content:
                        if isinstance(c, dict) and c.get("text"):
                            parts.append(c["text"])
                    if parts:
                        return {"type": "tool_result", "text": "\n".join(parts),
                                "sessionID": ""}
                return {"type": "tool_result", "text": str(result), "sessionID": ""}
            if tool_name:
                full_tool = f"{server}.{tool_name}" if server else tool_name
                return {"type": "tool_use", "tool": full_tool,
                        "input": arguments, "sessionID": ""}
            return None

        if item_type == "file_change":
            changes = item.get("changes", []) or []
            if is_completed and changes:
                return {"type": "tool_use", "tool": "apply_patch",
                        "input": {"changes": changes},
                        "sessionID": ""}
            return None

        if item_type == "web_search":
            query = item.get("query", "")
            if query and is_completed:
                return {"type": "text", "text": f"[web_search] {query}",
                        "sessionID": ""}
            return None

        if item_type == "todo_list":
            return None

        if item_type == "error":
            msg = item.get("message", str(item))
            return {"type": "error", "message": msg}

        return {"type": "other", "raw": f"{event_type}:{item_type}"}

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        return env
