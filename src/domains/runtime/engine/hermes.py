import os
import re
import subprocess
import threading
import json as _json
from .base import AgentRuntime
from .prompt_argv import option_value_args


class HermesRuntime(AgentRuntime):
    name = "hermes"
    binary = "hermes"
    # issue #351: hermes 为真 exe（不经 cmd 壳），显式保持 argv 传 prompt，
    # 不随基类 prompt_via_stdin=True 默认值变化（chat -q/-z 的 prompt 为位置参数）。
    prompt_via_stdin = False

    def __init__(self):
        super().__init__()
        self._cli_ok: bool | None = None
        self._cli_probe_lock = threading.Lock()
        self._verbose_ok: bool | None = None
        self._verbose_probe_lock = threading.Lock()

    # [沙箱迁移 i7 漏移植恢复 2026-11-11] 云沙箱路径返回 ACP backend（JSON-RPC 协议，
    # 流式事件回传）。基类默认返回 self（NDJSON CLI 路径，hermes chat -q 无流式——
    # 云任务执行期间前端实时日志全静默）。HermesACPBackend.protocol='acp'，
    # _run_cloud_sandbox 走 CubeSandboxTransport + _run_acp_session，text/reasoning
    # 事件边执行边 report_messages。此前 override 丢失 → isinstance(CloudBackendProvider)
    # 恒 False → 云沙箱 hermes 走 CLI fallback（chat -q exit 127，VOD 沙箱任务实测）。
    def cloud_backend(self):
        from src.domains.runtime.agents.hermes_acp import HermesACPBackend
        return HermesACPBackend()

    # [P0a A3] 本机路径 ACP 能力钩子：executor.stream_agent 按 callable(acp_backend)
    # 分派统一 _stream_acp（不再按引擎名）。hermes 本机执行恒走 ACP。
    def acp_backend(self):
        from src.domains.runtime.agents.hermes_acp import HermesACPBackend
        return HermesACPBackend()

    def _probe_cli_flag(self) -> bool:
        with self._cli_probe_lock:
            if self._cli_ok is not None:
                return self._cli_ok
            ok = False
            try:
                res = subprocess.run([self.binary, "--help"],
                                     capture_output=True, text=True, timeout=10)
                ok = "--cli" in (res.stdout or "")
            except Exception:
                ok = False
            self._cli_ok = ok
            return ok

    def _probe_verbose_mode(self) -> bool:
        with self._verbose_probe_lock:
            if self._verbose_ok is not None:
                return self._verbose_ok
            ok = False
            try:
                res = subprocess.run([self.binary, "chat", "--help"],
                                     capture_output=True, text=True, timeout=10)
                ok = "-v" in (res.stdout or "") and "--verbose" in (res.stdout or "")
            except Exception:
                ok = False
            self._verbose_ok = ok
            return ok

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        verbose = self._probe_verbose_mode()
        if verbose:
            # v2: chat -q -v 模式，实时输出思考/工具/API 过程
            # verbose 级别由 HERMES_TOOL_PROGRESS_MODE env 控制（off→new→all→verbose）
            # 默认 new：只展示新消息和工具结果，不展示内部思考/API 细节，减少日志量
            args = ["chat"] + option_value_args("-q", prompt) + ["--yolo", "-v"]
        else:
            # 旧版回退：-z oneshot 模式（只在完成时输出最终文本）
            args = option_value_args("-z", prompt) + ["--yolo"]
            if self._probe_cli_flag():
                args.append("--cli")
        if session_id:
            args.append("--continue")
        return args

    def parse_output(self, line: str) -> dict | None:
        line = line.rstrip("\n\r")
        if not line.strip():
            return None


        m = re.search(r'\[thinking\]\s*(.+)', line)
        if m:
            return {"type": "reasoning", "text": m.group(1).strip(), "sessionID": ""}

        m = re.search(r'Tool call:\s*(\w+)\s+with args:\s*(.+)', line)
        if m:
            tool_name = m.group(1).strip()
            args_str = m.group(2).strip().rstrip("...")
            try:
                args_dict = _json.loads(args_str)
            except Exception:
                args_dict = {"raw": args_str}
            return {"type": "tool_use", "tool": tool_name, "input": args_dict, "sessionID": ""}

        m = re.search(r'Tool\s+(\w+)\s+completed in\s+([\d.]+)s', line)
        if m:
            return {"type": "tool_finish", "text": f"Tool {m.group(1)} completed ({m.group(2)}s)", "sessionID": ""}

        m = re.match(r'\s*Result:\s*(.+)', line)
        if m:
            return {"type": "tool_result", "text": m.group(1).strip(), "sessionID": ""}

        if "API Request - Model:" in line:
            m = re.search(r'API Request - Model:\s*([\w\-./]+)', line)
            model = m.group(1) if m else ""
            return {"type": "api_call", "text": f"API call → {model}", "sessionID": ""}

        if "API Response received" in line:
            return {"type": "api_response", "text": "API response received", "sessionID": ""}

        if "Conversation completed" in line:
            return {"type": "step_finish", "text": line.strip(), "sessionID": ""}

        m = re.match(r'session_id:\s*(\S+)', line)
        if m:
            return {"type": "session", "text": "", "sessionID": m.group(1)}

        if re.match(r'\d{2}:\d{2}:\d{2}\s+-\s+\S+\s+-\s+(DEBUG|INFO|WARNING|ERROR)', line):
            # 提取 INFO 级别中的有用信息作为 step_start / text
            m = re.search(r'- INFO\s+-\s+(.+)', line)
            if m:
                msg = m.group(1).strip()
                if "conversation turn:" in msg:
                    return {"type": "step_start", "text": msg, "sessionID": ""}
                return None
            return None

        if line.strip().startswith("📞 Tool"):
            return None
        if line.strip().startswith("Args:"):
            return None
        if "┊" in line:
            return None
        stripped_line = line.strip()
        if stripped_line.startswith('"') and '":' in stripped_line:
            return None
        if stripped_line == "}":
            return None
        if re.match(r'^[╭╰╰─│║┌└├┤┐┘┬┴┼]', line):
            return None
        if "✅ Tool" in line and "completed" in line:
            return {"type": "tool_finish", "text": line.strip(), "sessionID": ""}
        if "💬 Starting conversation:" in line:
            m = re.search(r"Starting conversation:\s*'(.+)'", line)
            return {"type": "step_start", "text": f"Conversation started: {m.group(1)[:80]}" if m else line.strip(), "sessionID": ""}
        if "🎉 Conversation completed" in line:
            return {"type": "step_finish", "text": "Conversation completed", "sessionID": ""}

        if re.match(r'^[🤖🔗🔑🔄📊⚠️🛠️✅]', line) and not line.strip().startswith("✅ Tool"):
            return None
        if "Enabled toolset" in line:
            return None
        if re.match(r'^🛠️.*Loaded \d+ tools', line):
            return None
        if "Final tool selection" in line:
            return None
        if "Context limit:" in line:
            return None
        if "Enabled toolsets:" in line:
            return None
        if "Some tools may not work" in line:
            return None
        if "Initializing agent" in line:
            return None
        if line.startswith("Query:"):
            return None
        if "Resume this session" in line:
            return None
        if line.strip().startswith("hermes --resume"):
            return None
        if re.match(r'^(Session|Duration|Messages):', line):
            return None
        if "AI Agent initialized" in line:
            return None
        if re.match(r'^[🔗🔑🔄]', line) or line.startswith("Using "):
            return None
        if re.match(r'^─+$', line):
            return None
        if "fallback_google" in line:
            return None

        # ── 剩余非日志纯文本行 → text 事件（最终回复片段）──
        # 旧版 -z 模式：每行都是最终回复文本
        # verbose 模式：最终回复在 Conversation completed 之后，以缩进纯文本行出现
        stripped = line.strip()
        if stripped:
            return {"type": "text", "text": stripped, "sessionID": ""}

        return None

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        # 工具进度级别：new = 只展示新消息/工具结果，不展示内部思考/API 细节
        # 减少子进程输出量 → 减少 state.db 写入 → 降低并发争锁概率
        # 级别：off(无) → new(新消息) → all(含思考) → verbose(全部含API)
        env["HERMES_TOOL_PROGRESS_MODE"] = os.environ.get("HERMES_TOOL_PROGRESS_MODE", "new")
        return env
