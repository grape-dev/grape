"""Hwcloud ACP 后端：通过 JSON-RPC over stdin/stdout 与 hwcloud CLI 通信。

hwcloud CLI = openagent-go（https://github.com/yusheng-g/openagent-go）构建产物
（OPENAGENT_BINARY_NAME=hwcloud ./build.sh）。接入设计见
docs/hwcloud-runtime-acp-design.md（阶段 0 实测行为已回填）。

复刻 hermes_acp.py 的 ACP JSON-RPC 模式（结构化通信、事件队列、分级超时），
差异点均来自阶段 0 实测（docs/hwcloud-runtime-acp-design.md「实测行为」小节）：

1. 启动命令：`hwcloud serve --acp`（hermes 是 `hwcloud acp` 子命令）。
2. mcpServers 必须传 `[]`（空数组）；传 `{}` 报 -32602 unmarshal 错误。
3. session/resume 对不存在的 sessionId 不报错、静默重建空会话——不能靠 resume
   报错触发降级。一期策略：**每次 task 直接 session/new**，多轮上下文靠
   prompt_builder 注入前序结论（对齐 codearts 现状）；resume 能力保留给
   chat 场景二期启用。
4. 噪音事件忽略：available_commands_update / available_skills_update /
   mcp_servers_update / session_info_update / usage_update。
5. 免审：per-task settings.json 的 default_mode:"auto"（等效 hermes 的
   HERMES_YOLO_MODE=1）；request_permission 自动应答保留兜底。
6. 配置隔离：OPENAGENT_CLI_CONFIG 指向 per-task settings.json，
   整个工作集（profile/plugins/会话）随之隔离（对齐 codearts 方案 G 思路）。
   会话目录不纳入 6h 清理（保留 sqlite 供 resume 长期续接，已确认决策）。

ACP 协议流程（与 hermes 同构）：
  1. 启动 `hwcloud serve --acp` 子进程
  2. 发 initialize → 握手
  3. 发 session/new → 获取 sessionId
  4. 发 session/prompt → 等 PromptResponse（stopReason）
  5. 期间收 session/update 通知（agent_message_chunk / tool_call / tool_call_update /
     agent_thought_chunk）
  6. 处理 session/request_permission（自动批准 allow_once）
  7. stdin EOF → hwcloud 退出

通信格式：每行一个 JSON-RPC 消息（NDJSON over stdin/stdout）
"""

import os

import json

import hashlib

import inspect

import time

import threading

import subprocess

import shutil

import re

from typing import Generator

from src.kernel.config import log
# Issue #4346：session/new 失败文案统一带稳定分类标记（服务端据此分流
# ENGINE_UNREACHABLE / SESSION_CREATE_BLOCKED / ENGINE_MISCONFIGURED）。
from src.domains.runtime.engine.session_guard import format_session_error as _format_session_error
# Issue #5054：尾部行数默认值单一来源（resource_stack），避免两处定义漂移。
from src.domains.runtime.engine.resource_stack import DEFAULT_OUTPUT_TAIL_LINES

_bwrap_fail_notified = False

def _note_bwrap_fail_once(message: str) -> None:
    """issue #500：bwrap 包装失败告警只发一次（后续降 DEBUG），防逐命令刷屏。

    放在调用方模块（而非 src.domains.runtime.agents.sandbox）是因为本函数需覆盖 sandbox
    自身导入失败的场景，此时不能依赖 sandbox 内的助手。
    """
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)

# ═══════════════ Issue #5054：长命令输出尾部回显 ═══════════════════════════
# hwcloud CLI = openagent-go，其 shell 工具命令超过等待阈值（默认 30s）会被后台化，
# 返回 `[process: <id>] PID ...` 快照 + `── output files ──` 三条落盘路径
# （stdout.log/stderr.log/exit.code，见 openagent-go tool/shell.go formatProcessRunning）。
# 旧行为：调用方只拿到快照，需自行翻 /tmp 日志确认结果。本层在工具结果上追加
# stdout/stderr 尾部 N 行、退出码与日志路径，并回写结构化字段，不改落盘格式。
_PROCESS_BANNER_RE = re.compile(
    r"^\[process:\s*(?P<id>[^\]]+)\]\s*PID:\s*(?P<pid>\d+)\s*[—\-]\s*(?P<status>.*)$")
_OUTPUT_FILES_MARK = "── output files ──"

# Issue #5300：后台化进程结束前输出文件为空，读取前等待 exit.code 落盘。
# 默认上限 120s，可经 HWCLOUD_PROCESS_WAIT_SECONDS 覆盖（任务 env 优先）。
DEFAULT_PROCESS_WAIT_SECONDS = 120.0
_PROCESS_POLL_INTERVAL = 0.1
# Issue #5300（H1）：等待计数器惰性初始化锁；主循环据此把「等待后台化结果」
# 视为活跃期，豁免 text 静默超时，避免等待期间被 assuming done 截断。
_WAIT_STATE_INIT_LOCK = threading.Lock()

# Issue #5300：幂等敏感、重试有副作用的命令（push 非幂等，盲目重试会产生
# cannot lock ref 误导——首次可能已成功）。命中且结果未确认时显式提示勿重试。
_RETRY_UNSAFE_RE = re.compile(
    r"(?:^|[\s;&|()])git\s+(?:push|tag\s+-d|branch\s+-D|reset\s+--hard|clean\s+-[a-z]*f)",
    re.IGNORECASE,
)


def _process_wait_seconds(env: dict | None = None) -> float:
    """后台化结果等待上限（秒）。`HWCLOUD_PROCESS_WAIT_SECONDS` 可覆盖，0 关闭等待。"""
    _src = (env or {}).get("HWCLOUD_PROCESS_WAIT_SECONDS") or \
        os.environ.get("HWCLOUD_PROCESS_WAIT_SECONDS")
    if _src in (None, ""):
        return DEFAULT_PROCESS_WAIT_SECONDS
    try:
        return max(0.0, float(_src))
    except (TypeError, ValueError):
        return DEFAULT_PROCESS_WAIT_SECONDS


def _is_retry_unsafe_command(command: str) -> bool:
    """命令是否属于幂等敏感/重试有副作用（如 git push）。"""
    return bool(_RETRY_UNSAFE_RE.search(command or ""))


_WAIT_KWARGS = ("wait", "wait_timeout", "poll_interval")


def _reader_accepted_wait_kwargs(reader) -> set:
    """回读器接受哪些完成等待参数（逐参检测）。

    Issue #5300（J2）：用 `inspect.signature` 判定能力，不用 `try/except TypeError`
    ——后者会把回读器内部真实的 TypeError 误判为「签名不兼容」并二次调用吞错。
    `**kwargs` 视为全部支持；否则只返回签名中显式声明的参数名，避免对
    「只接受 wait」的旧回读器附加 `wait_timeout`/`poll_interval` 触发 TypeError。
    """
    try:
        params = inspect.signature(reader).parameters
    except (TypeError, ValueError):
        return set()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return set(_WAIT_KWARGS)
    return {name for name in _WAIT_KWARGS if name in params}


def _call_process_reader(reader, snapshot: dict, lines: int,
                         wait: bool, wait_timeout: float) -> dict:
    """调用 process_output_reader，按签名能力逐参决定是否传等待参数。"""
    kwargs = {
        "stdout_path": snapshot.get("stdout_path", ""),
        "stderr_path": snapshot.get("stderr_path", ""),
        "exit_code_path": snapshot.get("exit_code_path", ""),
        "lines": lines,
    }
    if wait:
        accepted = _reader_accepted_wait_kwargs(reader)
        if "wait" in accepted:
            kwargs["wait"] = True
        if "wait_timeout" in accepted:
            kwargs["wait_timeout"] = wait_timeout
        if "poll_interval" in accepted:
            kwargs["poll_interval"] = _PROCESS_POLL_INTERVAL
    return reader(**kwargs)


def _output_tail_lines(env: dict | None = None) -> int:
    """尾部回显行数（任务 env 优先，回退 os.environ，默认 20，下限 1）。"""
    _src = (env or {}).get("HWCLOUD_OUTPUT_TAIL_LINES") or \
        os.environ.get("HWCLOUD_OUTPUT_TAIL_LINES")
    try:
        n = int(_src) if _src not in (None, "") else DEFAULT_OUTPUT_TAIL_LINES
    except Exception:
        n = DEFAULT_OUTPUT_TAIL_LINES
    return max(1, n)


def _env_truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _no_wrap_enabled(env: dict | None = None) -> bool:
    """全局原样透传开关（HWCLOUD_SESSION_NO_WRAP=1 → 不做尾部回显，输出原样透传）。"""
    if env and "HWCLOUD_SESSION_NO_WRAP" in env:
        return _env_truthy(env.get("HWCLOUD_SESSION_NO_WRAP"))
    return _env_truthy(os.environ.get("HWCLOUD_SESSION_NO_WRAP"))


def _tool_command_of(update: dict) -> str:
    """从 tool_call_update 里取原始命令（rawInput/input/parameters 的 command）。"""
    if not isinstance(update, dict):
        return ""
    raw = (update.get("rawInput") or update.get("input")
           or update.get("parameters") or {})
    if isinstance(raw, dict):
        return str(raw.get("command") or raw.get("cmd") or "")
    if isinstance(raw, str):
        return raw
    return ""


def _has_no_wrap_flag(command: str) -> bool:
    """命令中显式带 `--no-wrap` 时视为原样透传（不做尾部回显装饰）。"""
    return bool(re.search(r"(^|\s)--no-wrap(\s|$)", command or ""))


def _parse_process_snapshot(output_text: str) -> dict:
    """解析 openagent-go shell 的长命令快照，提取 pid/状态与三条落盘路径。

    仅当同时命中 `[process: ...]` 横幅与 `── output files ──` 段才认定为快照；
    非快照（普通命令完整输出）返回 {}，不影响既有行为。
    """
    if not output_text or "[process:" not in output_text or \
            _OUTPUT_FILES_MARK not in output_text:
        return {}
    head, _, tail = output_text.partition(_OUTPUT_FILES_MARK)
    info: dict = {}
    for line in head.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _PROCESS_BANNER_RE.match(line)
        if m:
            info["process_id"] = m.group("id").strip()
            info["pid"] = m.group("pid")
            info["status"] = m.group("status").strip()
            break
    if not info:
        return {}
    paths = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if not paths:
        return {}
    info["stdout_path"] = paths[0]
    info["stderr_path"] = paths[1] if len(paths) > 1 else ""
    info["exit_code_path"] = paths[2] if len(paths) > 2 else ""
    return info


def _format_tail_section(snapshot: dict, result: dict, lines: int,
                         warning: str = "") -> str:
    """把尾部回显段落拼到快照文本末尾（无尾部内容时至少回显日志路径）。"""
    chunks = []
    stdout_tail = (result.get("stdout_tail") or "").rstrip("\n")
    stderr_tail = (result.get("stderr_tail") or "").rstrip("\n")
    if stdout_tail:
        chunks.append(f"── stdout tail (last {lines} lines) ──\n{stdout_tail}")
    if stderr_tail:
        chunks.append(f"── stderr tail (last {lines} lines) ──\n{stderr_tail}")
    exit_code = result.get("exit_code")
    if exit_code is not None:
        chunks.append(f"[exit code: {exit_code}]")
    log_path = result.get("log_path") or snapshot.get("stdout_path") or ""
    if log_path:
        chunks.append(f"[log: {log_path}]")
    if warning:
        chunks.append(warning)
    if not chunks:
        return ""
    return "\n" + "\n".join(chunks) + "\n"


def _global_timeout_for(max_exec_seconds: float, env: dict | None = None) -> float:
    """hwcloud ACP 内循环全局墙钟上限（#282 对齐，与 hermes_acp 同一配置源）。

    取 RUNTIME_TASK_TIMEOUT（与 src/domains/runtime/engine/agent.py 任务级看门狗同源、同默认值），
    下限保护 max_exec_seconds。

    Issue #470：任务级 env 优先（服务端经 env_extra 注入的统一配置值），
    os.environ 次之，默认 3600——与 hermes_acp 同模式。
    """
    _src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
    try:
        _v = float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        _v = 3600.0
    return max(_v, float(max_exec_seconds))

_PROVIDER_NAME = "opengw"

def _build_task_settings(iso_home: str) -> str:
    """在 per-task 目录写 settings.json（opengw provider + default_mode=auto）。

    模型配置优先读环境变量（env_extra 可按 task 覆盖）；缺省回退全局
    ~/.hwcloud/settings.json 已有内容（若存在则整文件复制，仅覆写 default_mode）。

    返回 ""（空串）表示两层配置都无 provider（env 未注入且全局 settings.json
    不存在/无 provider 段）——此时调用方不应设置 OPENAGENT_CLI_CONFIG，让
    hwcloud 用自己的默认配置链（~/.hwcloud 或 devspace 预置，如华为云 MaaS）。
    seq#561 教训：强制重定位到空配置会报 "no model configured"，把设备本地
    能用的配置（直接对话正常、探活正常——探活本就不设 OPENAGENT_CLI_CONFIG）
    屏蔽掉。codearts/hermes/opencode 均为"设备本地自给配置"模式，hwcloud
    对齐此语义。
    """
    settings_path = os.path.join(iso_home, "settings.json")

    base_url = os.environ.get("HWCLOUD_PROVIDER_BASE_URL", "")
    api_key = os.environ.get("HWCLOUD_PROVIDER_API_KEY", "")
    models_raw = os.environ.get("HWCLOUD_PROVIDER_MODELS", "")
    models = [m.strip() for m in models_raw.split(",") if m.strip()] if models_raw else []

    cfg: dict = {}
    # 回退：复制全局 settings.json 的 provider 段（worker 机器预配置）
    global_cfg_path = os.path.join(os.path.expanduser("~"), ".hwcloud", "settings.json")
    if os.path.isfile(global_cfg_path):
        try:
            with open(global_cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    provider = dict(cfg.get("provider", {}))
    if base_url or api_key or models:
        p = dict(provider.get(_PROVIDER_NAME, {}))
        if base_url:
            p["base_url"] = base_url
        if api_key:
            p["api_key"] = api_key
        if models:
            p["models"] = models
        provider[_PROVIDER_NAME] = p
    # 无任何 provider 配置 → 返回空串，调用方不重定位配置（见 docstring）
    if not provider:
        return ""

    cfg["provider"] = provider
    # 免审（阶段 0 实测确认：default_mode=auto 全程无 request_permission）
    cfg["default_mode"] = "auto"

    os.makedirs(iso_home, exist_ok=True)
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(settings_path, 0o600)
    try:
        os.chmod(iso_home, 0o700)
    except Exception:
        pass
    return settings_path

def _task_home_root() -> str:
    """per-task hwcloud 数据目录根（~/.cache/hwcloud-acp-homes/，按 cwd-hash 分片）。

    cwd-hash 稳定路径（非随机临时目录）：会话 sqlite 持久化，同仓库下次执行
    session/resume 可续接（对齐 hermes_acp HERMES_HOME overlay 同一决策）。
    不纳入 6h 清理（已确认决策 2026-10-12）。
    """
    root = os.path.join(os.path.expanduser("~"), ".cache", "hwcloud-acp-homes")
    os.makedirs(root, exist_ok=True)
    return root

class HwcloudACPBackend:
    """hwcloud ACP 后端 — 不走 build_args/parse_output，直接 stream_execute yield 事件。"""
    name = "hwcloud"
    binary = "hwcloud"
    prompt_via_stdin = False  # ACP 模式不用 stdin 传 prompt，用 JSON-RPC

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        # provider 凭据经 env_extra 按 task 注入（_build_task_settings 读取），
        # get_env 不预置——避免多任务共享进程级 env 串扰。
        return env

    def stream_execute(
        self,
        prompt: str,
        cwd: str,
        session_id: str = "",
        env: dict | None = None,
        max_exec_seconds: int = 600,
        agent_label: str = "",
    ) -> Generator:
        """ACP 协议执行，yield (event_type, data) 事件。

        事件类型与 stream_agent / hermes_acp 兼容：
        - ("step_start", str)
        - ("text", str)
        - ("reasoning", str)
        - ("tool_use", {"tool": str, "input": dict})
        - ("tool_finish", {"text": str, "tool": str, "tool_call_id": str})
        - ("tool_result", str)
        - ("step_finish", str)
        - ("done", {"exit_code": int, "text": str, "oc_session_id": str, "errors": list, "stderr": str})

        session_id 一期不使用（resume 不校验存在性，静默空会话有丢上下文风险，
        见设计文档实测行为 §5）：每次 task 直接 session/new。
        """
        label = f"{agent_label} " if agent_label else ""
        agent_cmd = shutil.which(self.binary) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}hwcloud ACP CLI not found in PATH")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": ["hwcloud not found"], "stderr": ""
            })
            return

        # ── per-task 数据目录（OPENAGENT_CLI_CONFIG 重定位整个工作集）──
        _cwd_hash = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
        iso_home = os.path.join(_task_home_root(), _cwd_hash)
        # 合并调用方注入的 provider env（_build_task_settings 读的是 os.environ，
        # 这里把 env(dict) 中的值临时注入——避免永久污染 worker 进程环境）
        _provider_env_keys = ("HWCLOUD_PROVIDER_BASE_URL", "HWCLOUD_PROVIDER_API_KEY",
                              "HWCLOUD_PROVIDER_MODELS")
        _saved_env = {}
        try:
            for k in _provider_env_keys:
                if env and env.get(k):
                    _saved_env[k] = os.environ.get(k)
                    os.environ[k] = env[k]
            settings_path = _build_task_settings(iso_home)
        finally:
            for k, v in _saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        proc_env = dict(env) if env else os.environ.copy()
        if settings_path:
            # 有 grape 侧配置（env 注入或全局回退）→ per-task 重定位整个工作集
            proc_env["OPENAGENT_CLI_CONFIG"] = settings_path
        # else: 无任何 provider 配置 → 不重定位，hwcloud 用自己的默认配置链
        # （devspace 等设备自带配置场景；会话落设备默认位置，放弃 per-task
        # 会话隔离——功能优先于隔离，见 _build_task_settings docstring）

        log.info(f"{label}hwcloud ACP starting: settings={settings_path or '(device default)'} cwd={cwd}")

        # ── 启动 hwcloud serve --acp 子进程 ──
        _popen_kwargs = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        # 文件系统隔离（issue #500：GRAPE_AGENT_SANDBOX 关闭时先短路，
        # 不进入 sandbox 导入/包装/告警路径，杜绝 wrap failed 刷屏噪音）
        _acp_cmd = [agent_cmd, "serve", "--acp"]
        try:
            from src.kernel.config import GRAPE_AGENT_SANDBOX as _sbx_on
        except Exception:
            _sbx_on = False
        if _sbx_on:
            try:
                from src.domains.runtime.agents.sandbox import build_bwrap_cmd
                _wrap = build_bwrap_cmd(cwd, backend_name="hwcloud")
                if _wrap:
                    _acp_cmd = _wrap + _acp_cmd
                    log.info(f"{label}hwcloud ACP sandboxed via bwrap (cwd={cwd})")
            except Exception as _bw_e:
                _note_bwrap_fail_once(
                    f"{label}hwcloud ACP bwrap wrap failed, running unsandboxed: {_bw_e}")

        proc = subprocess.Popen(
            _acp_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=proc_env, bufsize=0, **_popen_kwargs
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        # 注册到全局进程表（供 shutdown 时终止）—— 延迟导入避免循环引用
        try:
            from src.domains.runtime.engine.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        # TaskResourceStack: unified resource lifecycle (effect/dispose pattern)
        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        _res = TaskResourceStack(task_id="", cwd=cwd)
        _res.track_proc(proc)

        collected_text = []
        new_session_id = session_id
        error_events = []

        # chat 任务完成检测参数（与 hermes_acp 同参）：text 稳定 3s + 空闲 5s
        _CHAT_STABLE_SECONDS = 3
        _CHAT_IDLE_SECONDS = 5
        _chat_first_text_time = 0.0
        _chat_last_text_time = 0.0
        _is_chat_task = False
        if env:
            _evt = env.get("DEVOPS_EVENT_TYPE", "") or ""
            _ag = env.get("AGENT_NAME", "") or ""
            _is_chat_task = (_evt == "chat") or ("chat" in _ag.lower())

        # ── ACP JSON-RPC 客户端 ──
        client = _HwcloudACPSimpleClient(
            stdin=proc.stdin,
            stdout=proc.stdout,
            label=label,
            on_message=lambda msg_type, content: None,  # 占位，下面重新设
        )
        # Issue #5054：长命令尾部回显配置（N 可配，默认 20）+ TaskResourceStack 回读器。
        client.output_tail_lines = _output_tail_lines(env)
        client.no_wrap_all = _no_wrap_enabled(env)
        client.process_wait_seconds = _process_wait_seconds(env)
        client.process_output_reader = _res.read_process_output
        client.track_process_output = _res.track_process_output
        client.process_results = []

        # 事件队列：reader 线程 → 主循环
        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        prompt_error: str = ""

        # 文本缓冲区：ACP 每次只发几个 token 的 chunk，缓冲到换行或一定长度再 flush
        _text_buf = []
        _think_buf = []
        _BUF_MAX = 200  # 字符上限，避免过长不 flush

        def _flush_text():
            if _text_buf:
                line = "".join(_text_buf)
                _text_buf.clear()
                if line.strip():
                    collected_text.append(line)
                    _enqueue("text", line)

        def _flush_thinking():
            if _think_buf:
                line = "".join(_think_buf)
                _think_buf.clear()
                if line.strip():
                    _enqueue("reasoning", line)

        def _on_message(msg_type: str, content):
            """ACP 通知回调 → 缓冲 chunk，换行或积累到 _BUF_MAX 再 flush"""
            if msg_type == "text":
                _text_buf.append(content)
                if "\n" in content or sum(len(s) for s in _text_buf) >= _BUF_MAX:
                    _flush_text()
                    if _is_chat_task and collected_text and not prompt_done.is_set():
                        nonlocal _chat_first_text_time, _chat_last_text_time
                        if _chat_first_text_time == 0:
                            _chat_first_text_time = time.time()
                        _chat_last_text_time = time.time()
                        _chat_stable = (time.time() - _chat_first_text_time) >= _CHAT_STABLE_SECONDS
                        _chat_idle = (time.time() - _chat_last_text_time) >= _CHAT_IDLE_SECONDS
                        if _chat_stable and _chat_idle:
                            log.info(f"{label}hwcloud ACP chat task text stable for {_CHAT_IDLE_SECONDS}s, assuming done")
                            prompt_result["stopReason"] = "end_turn"
                            prompt_done.set()
            elif msg_type == "thinking":
                _think_buf.append(content)
                if "\n" in content or sum(len(s) for s in _think_buf) >= _BUF_MAX:
                    _flush_thinking()
            elif msg_type == "tool_use":
                _flush_text()   # 工具调用前 flush 残留文本
                _flush_thinking()
                _enqueue("tool_use", content)
            elif msg_type == "tool_finish":
                _flush_text()
                _flush_thinking()
                _enqueue("tool_finish", content)
            elif msg_type == "tool_result":
                _enqueue("tool_result", content)

        def _enqueue(et, data):
            with queue_lock:
                event_queue.append((et, data))

        client.on_message = _on_message
        client.on_prompt_done = lambda result: (
            prompt_result.update(result),
            prompt_done.set(),
        )
        client.on_prompt_error = lambda err: (
            error_events.append(err),
            prompt_done.set(),
        )

        # ── reader 线程：非阻塞读 stdout（hermes acp 实测一次性 flush 多行，
        #    readline 只读第一行就阻塞；hwcloud 同样按行 NDJSON，沿用 select 方案）──
        import select as _select
        _fd = proc.stdout.fileno()
        import sys as _sys
        if _sys.platform != "win32":
            import fcntl as _fcntl
            _fl = _fcntl.fcntl(_fd, _fcntl.F_GETFL)
            _fcntl.fcntl(_fd, _fcntl.F_SETFL, _fl | os.O_NONBLOCK)

        _read_buf = b""

        def _reader():
            nonlocal _read_buf
            try:
                if _sys.platform == "win32":
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            break
                        line_str = line.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            client.handle_line(line_str)
                        except Exception as e:
                            log.warning(f"{label}hwcloud ACP handle_line error: {e}")
                else:
                    while True:
                        readable, _, _ = _select.select([_fd], [], [], 0.5)
                        if not readable:
                            if proc.poll() is not None:
                                break
                            continue
                        try:
                            chunk = proc.stdout.read(4096)
                        except (BlockingIOError, OSError):
                            continue
                        if not chunk:
                            break
                        _read_buf += chunk
                        while b"\n" in _read_buf:
                            line, _read_buf = _read_buf.split(b"\n", 1)
                            line_str = line.decode("utf-8", errors="replace").strip()
                            if not line_str:
                                continue
                            try:
                                client.handle_line(line_str)
                            except Exception as e:
                                log.warning(f"{label}hwcloud ACP handle_line error: {e}")
            except Exception as e:
                log.warning(f"{label}hwcloud ACP reader exception: {e}")
            finally:
                reader_done.set()
                log.info(f"{label}hwcloud ACP reader EOF")

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        _track_proc(proc)

        # stderr 收集线程（截断保留 500 字符）
        _stderr_chunks = []

        def _stderr_reader():
            try:
                _stderr = proc.stderr
                while True:
                    chunk = _stderr.read(4096)
                    if not chunk:
                        break
                    _stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
            except Exception:
                pass

        threading.Thread(target=_stderr_reader, daemon=True).start()

        try:
            # ── 1. initialize 握手 ──
            init_result, init_err = client.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                # 声明 fs 能力：openagent OnInitialize 按 clientCapabilities gate
                # Agent→Client RPC 工具注册（fs/read_text_file 等，server.go:1274——
                # 不声明则这些工具被裁掉，LLM 拿不到；terminal 不声明，grape 无法
                # 承载交互终端，agent 用自带 shell 工具）。
                # _handle_agent_request 已实现这两个方法的真实读写。
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": True},
                },
            }, timeout=100)
            if init_err:
                error_events.append(f"initialize failed: {init_err}")
                yield ("done", _done_result(-1, "", session_id, error_events, ""))
                return

            log.info(f"{label}hwcloud ACP initialized")

            # ── 2. session/new（一期：不 resume——resume 不校验存在性，
            #    静默空会话有丢上下文风险，见设计文档实测行为 §5）──
            yield ("step_start", "Step 1 started (session: ACP)")
            cwd_arg = cwd if cwd else "."
            result, err = client.request("session/new", {
                "cwd": cwd_arg,
                # 阶段 0 实测：mcpServers 必须空数组 []，传 {} 报 -32602
                "mcpServers": [],
            }, timeout=100)
            if err:
                error_events.append(_format_session_error("session/new", err))
                yield ("done", _done_result(-1, "", session_id, error_events, ""))
                return
            new_session_id = _extract_session_id(result) or ""
            log.info(f"{label}hwcloud ACP session: {new_session_id[:24]}...")
            # 清理残留的 _pending entry
            with client._lock:
                for _pid in list(client._pending.keys()):
                    client._pending.pop(_pid, None)

            # ── 3. session/prompt（fire-and-forget）──
            with client._lock:
                _prompt_id = client._next_id
                client._next_id += 1
            _prompt_evt = threading.Event()
            with client._lock:
                client._pending[_prompt_id] = _prompt_evt

            def _send_prompt(_pid=_prompt_id, _sp=prompt):
                msg = {"jsonrpc": "2.0", "id": _pid, "method": "session/prompt",
                       "params": {"sessionId": new_session_id,
                                  "prompt": [{"type": "text", "text": _sp}]}}
                client._prompt_req_id = _pid
                try:
                    client.write_line((json.dumps(msg) + "\n").encode("utf-8"))
                except Exception as e:
                    error_events.append(f"send prompt: {e}")
                    prompt_done.set()

            prompt_thread = threading.Thread(target=_send_prompt, daemon=True)
            prompt_thread.start()

            # ── 4. 内循环：从队列消费事件 + 等 prompt 完成 ──
            _last_activity = time.time()
            _global_start = time.time()
            # 工具静默超时（RUNTIME_TOOL_SILENT_TIMEOUT env 可调，默认 900s）：
            # hwcloud 的 shell 工具是长阻塞单工具（apt/pip 装 playwright+chromium
            # 数百 MB 全程无 ACP 事件），300s 会在正常安装中途硬杀（seq#554 实测：
            # 12:00:33 发起安装 → 12:05:33 恰 300s 判 timeout，任务 failed）。
            # 静默超时只防 agent 挂死——全局上限已由 _GLOBAL_TIMEOUT
            # （RUNTIME_TASK_TIMEOUT，默认 3600s）兜底，单工具静默放宽不放大总时长。
            _silent_src = (env or {}).get("RUNTIME_TOOL_SILENT_TIMEOUT") or \
                os.environ.get("RUNTIME_TOOL_SILENT_TIMEOUT", "900")
            try:
                _SILENT_TIMEOUT = float(_silent_src)
            except Exception:
                _SILENT_TIMEOUT = 900.0
            _TEXT_SILENT_TIMEOUT = 60  # text 输出后 60s 无后续 → 视为完成（响应丢失兜底）
            _GLOBAL_TIMEOUT = _global_timeout_for(max_exec_seconds, env)
            _last_event_type = ""   # 记录最后一次事件类型
            _timeout_secs = None    # Issue #494：触发超时的实际上限秒数（归因文案用）

            while True:
                with queue_lock:
                    if event_queue:
                        events = event_queue[:]
                        event_queue.clear()
                    else:
                        events = []

                if events:
                    _last_activity = time.time()
                    for et, data in events:
                        _last_event_type = et
                        yield (et, data)

                # Issue #5300（H1）：reader 线程正在等待后台化命令 exit.code/输出
                # settle 时视为活跃期——更新活动时间，豁免下方 text 静默超时，
                # 否则等待期间末事件为 text 会在 60s 被 assuming done 截断任务。
                if getattr(client, "process_wait_active", False):
                    _last_activity = time.time()

                if prompt_done.is_set():
                    break

                # hwcloud 进程退出但没发 PromptResponse → 兼容性兜底
                if reader_done.is_set() and not prompt_done.is_set():
                    if collected_text:
                        log.info(f"{label}hwcloud ACP reader EOF with {len(collected_text)} text chunks, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    error_events.append("hwcloud process exited before prompt completed")
                    break

                # 分级超时：text 后 60s → 视为完成（PromptResponse 丢失）；
                #   tool 后 300s → 超时终止
                elapsed_silent = time.time() - _last_activity
                if _last_event_type == "text" and elapsed_silent > _TEXT_SILENT_TIMEOUT:
                    log.info(f"{label}hwcloud ACP silent {elapsed_silent:.0f}s after text, assuming done (response lost)")
                    prompt_result["stopReason"] = "end_turn"
                    break
                if elapsed_silent > _SILENT_TIMEOUT:
                    log.warning(f"{label}hwcloud ACP silent {elapsed_silent:.0f}s, timeout")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _SILENT_TIMEOUT
                    break

                # 全局超时（#282：对齐外层 RUNTIME_TASK_TIMEOUT，默认 3600s）
                if time.time() - _global_start > _GLOBAL_TIMEOUT:
                    _gt_src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
                    _gt_src_txt = f"env RUNTIME_TASK_TIMEOUT={_gt_src}" if _gt_src else "default 3600s"
                    log.warning(f"{label}hwcloud ACP global timeout ({_GLOBAL_TIMEOUT:.0f}s, {_gt_src_txt}) exceeded")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _GLOBAL_TIMEOUT
                    break

                time.sleep(0.05)

            # ── 5. 收尾 ──
            _flush_text()
            _flush_thinking()

            stop_reason = prompt_result.get("stopReason", "")
            log.info(f"{label}hwcloud ACP done: stopReason={stop_reason}")

            # Issue #494：超时失败显式归因——stopReason=timeout 时 stderr/errors 常
            # 为空（timeout 杀进程无遗言），补「执行超时（Ns）」文案进 errors，
            # 经 done → worker/直接收口写入 agent_tasks.errors 并透出事件流/前端。
            if stop_reason == "timeout" and not error_events:
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                error_events.append(timeout_error_text(
                    _timeout_secs if _timeout_secs is not None else _GLOBAL_TIMEOUT,
                    "hwcloud ACP stopReason=timeout"))

            # 信息透传修复（seq#559 排障盲点）：stopReason=error 时把 PromptResponse
            # 里的 error 详情补进 error_events——旧实现只置 stopReason 不带消息，
            # error_events 为空 → done.errors 空 → worker fail 上报只剩
            # "engine exit_code=-1, errors: "（空壳），真实原因（如旧版二进制
            # 协议不兼容的 JSON-RPC error message）无法到达服务端，排障只能登机器。
            if stop_reason == "error" and not error_events:
                _pr = prompt_result.get("result") or {}
                if isinstance(_pr, dict) and isinstance(_pr.get("error"), dict):
                    _em = _pr["error"].get("message", str(_pr["error"]))[:300]
                    error_events.append(f"prompt error: {_em}")

            yield ("step_finish", f"Step 1 done (stopReason={stop_reason})")

            # 消费残留事件
            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            # 关闭 stdin 让 hwcloud 退出
            try:
                proc.stdin.close()
            except Exception:
                pass

            # 等待进程退出（grace 5s）
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _safe_terminate(proc, f"{label}hwcloud ACP")

            reader_thread.join(timeout=3)

            # 消费残留事件
            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            stderr_output = ""
            try:
                stderr_output = "".join(_stderr_chunks)[:500]
            except Exception:
                pass

            # exit_code 判定
            if stop_reason == "end_turn" and not error_events:
                exit_code = 0
            elif stop_reason == "timeout":
                exit_code = -1
            elif stop_reason == "error":
                exit_code = -1
            elif error_events:
                exit_code = proc.returncode if proc.returncode is not None else -1
            else:
                exit_code = 0

            full_text = "\n".join(collected_text)

            _done = {
                "exit_code": exit_code,
                "text": full_text,
                "oc_session_id": new_session_id,
                "errors": error_events,
                "stderr": stderr_output[:500],
                "backend": "hwcloud",
            }
            # Issue #5054：长命令进程结果结构化归档（{exit_code, stdout_tail, log_path}）。
            _proc = getattr(client, "process_results", None)
            if _proc:
                _done["process_results"] = list(_proc)
            yield ("done", _done)

        except Exception as e:
            log.error(f"{label}hwcloud ACP exception: {e}", exc_info=True)
            error_events.append(str(e))
            _exc_done = {
                "exit_code": -1, "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events, "stderr": "",
            }
            _proc = getattr(client, "process_results", None)
            if _proc:
                _exc_done["process_results"] = list(_proc)
            yield ("done", _exc_done)
        finally:
            # Unified cleanup via TaskResourceStack
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                _safe_terminate(proc, f"{label}hwcloud ACP")
            # iso_home 不清理：会话 sqlite 供 session/resume 长期续接（已确认决策），
            # settings.json 含明文 api_key 但目录已 0700。
            _res.dispose(kill_procs=False)

# ═══════════════ [P0-1/A5] ACP 客户端单源化（2026-11-13 spec）═══════════════
# 机制（transport/pending/生命周期/收线分派）迁至 acp_client.py；本文件只保留
# hwcloud 引擎 quirk（fs RPC 实盘服务 / 噪音过滤清单 / plan_update 透传），
# 在薄子类覆写。aishell_acp 的客户端自此直接 import acp_client 单源。
from src.domains.runtime.agents.acp_client import (  # noqa: F401
    _ACPSimpleClient as _ACPSimpleClientBase,
    _UPDATE_TYPE_MAP,
    _normalize_update_type,
    _tool_name_from_title,
)

# hwcloud 噪音事件（阶段 0 实测）：新会话首轮必发 available_*/mcp_servers/
# session_info/usage_update——不进 grape 事件流。
_IGNORED_UPDATE_TYPES = {
    "available_commands_update",
    "available_skills_update",
    "mcp_servers_update",
    "session_info_update",
    "usage_update",
}


class _HwcloudACPSimpleClient(_ACPSimpleClientBase):
    """hwcloud 版 ACP 客户端 = 单源机制 + hwcloud quirk 覆写（不复制基类代码）。"""

    def _ensure_wait_state(self):
        """惰性初始化后台化结果等待计数器（reader 线程写 / 主循环读）。"""
        if getattr(self, "_process_wait_lock", None) is None:
            with _WAIT_STATE_INIT_LOCK:
                if getattr(self, "_process_wait_lock", None) is None:
                    self._process_wait_lock = threading.Lock()
                    self._process_wait_count = 0

    def process_wait_begin(self):
        self._ensure_wait_state()
        with self._process_wait_lock:
            self._process_wait_count += 1

    def process_wait_end(self):
        self._ensure_wait_state()
        with self._process_wait_lock:
            if self._process_wait_count > 0:
                self._process_wait_count -= 1

    @property
    def process_wait_active(self) -> bool:
        lock = getattr(self, "_process_wait_lock", None)
        if lock is None:
            return False
        with lock:
            return getattr(self, "_process_wait_count", 0) > 0

    def _ignore_update(self, update_type_norm: str) -> bool:
        return update_type_norm in _IGNORED_UPDATE_TYPES

    def _fs_read_text_file(self, raw: dict, req_id):
        # Agent→Client RPC：agent 读客户端侧文件（Agent→Client tools 的底层调用，
        # initialize 已声明 fs.readTextFile 能力）。grape 环境本就有全盘文件访问。
        params = raw.get("params") or {}
        path = params.get("path") or ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": content}}
        except Exception as e:
            resp = {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32000, "message": f"read {path}: {e}"}}
        self._write_response(resp)

    def _fs_write_text_file(self, raw: dict, req_id):
        # Agent→Client RPC：agent 写客户端侧文件（initialize 已声明 fs.writeTextFile）。
        import os as _os
        params = raw.get("params") or {}
        path = params.get("path") or ""
        content = params.get("content") or ""
        try:
            _pd = _os.path.dirname(path)
            if _pd:
                _os.makedirs(_pd, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        except Exception as e:
            resp = {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32000, "message": f"write {path}: {e}"}}
        self._write_response(resp)

    def _decorate_tool_output(self, output_text: str, update: dict) -> tuple[str, dict]:
        """Issue #5054：长命令进程快照 → 追加 stdout/stderr 尾部 + 结构化字段。

        - `--no-wrap`（命令参数）或 `HWCLOUD_SESSION_NO_WRAP=1`（全局）→ 原样透传；
        - 非进程快照（普通命令完整输出）→ 不改动；
        - 快照 → 经 TaskResourceStack 回读 stdout/stderr 尾部 N 行、exit.code，
          返回 `{exit_code, stdout_tail, stderr_tail, log_path, completed}`
          供 tool_finish/done 归档；`completed` 以回读器判定为准。
        """
        if getattr(self, "no_wrap_all", False):
            return output_text, {}
        # openagent-go 仅在 pending tool_call 带 rawInput，completed update 不带；
        # 单命令 `--no-wrap` 需按 toolCallId 回查 tool_call 阶段缓存的命令。
        _command = _tool_command_of(update) or getattr(self, "_tool_command_cache", {}).get(
            str(update.get("toolCallId", "")), "")
        if _has_no_wrap_flag(_command):
            return output_text, {}
        snapshot = _parse_process_snapshot(output_text)
        if not snapshot:
            return output_text, {}

        lines = int(getattr(self, "output_tail_lines", DEFAULT_OUTPUT_TAIL_LINES))
        # Issue #5300：后台化快照返回时子进程可能仍在运行（output 文件为空）。
        # 先以 exit.code 为完成哨兵阻塞等待（受 HWCLOUD_PROCESS_WAIT_SECONDS 限），
        # 落盘可读后再回读，避免空 exit_code/stdout/stderr。
        wait_seconds = float(getattr(self, "process_wait_seconds", 0.0) or 0.0)
        # Issue #5300：只要拿到快照就带 wait 回读——即使 exit.code 已就绪，也等
        # stdout/stderr 大小 settle（openagent-go 可能先写 exit.code 再 flush）。
        should_wait = bool(snapshot.get("exit_code_path")) and wait_seconds > 0
        reader = getattr(self, "process_output_reader", None)
        if callable(reader):
            if should_wait:
                # H1：等待期间登记忙碌，主循环据此豁免 text 静默超时；快照命令的
                # stdout/stderr 已重定向到文件，ACP pipe 不会被该命令写满，等待
                # 不会阻塞 reader 排空（无背压死锁）。
                self.process_wait_begin()
            try:
                result = _call_process_reader(
                    reader, snapshot, lines,
                    wait=should_wait,
                    wait_timeout=wait_seconds,
                )
            finally:
                if should_wait:
                    self.process_wait_end()
        else:
            result = {"exit_code": None, "stdout_tail": "", "stderr_tail": "",
                      "log_path": snapshot.get("stdout_path", ""), "completed": False}
        tracker = getattr(self, "track_process_output", None)
        if callable(tracker):
            try:
                tracker(snapshot.get("stdout_path", ""),
                        snapshot.get("stderr_path", ""),
                        snapshot.get("exit_code_path", ""))
            except Exception as _track_e:
                log.warning(f"{self.label}track_process_output failed: {_track_e}")

        # Issue #5300（J1）：统一以回读器返回的 completed 为准，不再用 exit_code
        # 重算（避免与 resource_stack 内部判定不一致的竞态）。
        completed = result.get("completed")
        if completed is None:
            completed = result.get("exit_code") is not None
        completed = bool(completed)
        retry_unsafe = _is_retry_unsafe_command(_command)
        warning = ""
        if not completed:
            if retry_unsafe:
                warning = (
                    "[result unknown] 该命令重试有副作用（如 git push 可能已成功），"
                    "请先核对远端 ref / PR 状态（git ls-remote、git-repo pulls get）"
                    "再决定是否重试，勿盲目重试。"
                )
            else:
                warning = (
                    "[result unknown] 进程仍未结束或 exit.code 未落盘，"
                    f"请查看日志确认后再决定是否重试（等待上限 {wait_seconds:g}s）。"
                )
        structured = {
            "exit_code": result.get("exit_code"),
            "stdout_tail": result.get("stdout_tail", ""),
            "stderr_tail": result.get("stderr_tail", ""),
            "log_path": result.get("log_path", "") or snapshot.get("stdout_path", ""),
            "completed": completed,
        }
        if not completed:
            structured["retry_unsafe"] = retry_unsafe
        # Issue #5054：按 toolCallId 去重，重复 completed update 不产生重复归档。
        _seen = getattr(self, "_process_result_ids", None)
        if _seen is None:
            _seen = set()
            self._process_result_ids = _seen
        _tool_call_id = str(update.get("toolCallId") or "")
        try:
            if not _tool_call_id or _tool_call_id not in _seen:
                self.process_results.append(structured)
                if _tool_call_id:
                    _seen.add(_tool_call_id)
        except Exception as _append_e:
            log.warning(f"{self.label}append process_result failed: {_append_e}")
        return output_text + _format_tail_section(snapshot, structured, lines,
                                                   warning=warning), structured

    def _process_extra_update(self, update_type_norm: str, update: dict):
        # hwcloud 新增：计划条目更新，映射 text 透传（一期不单独建事件类型）
        if update_type_norm == "plan_update":
            entries = update.get("entries", [])
            if isinstance(entries, list):
                titles = []
                for e in entries:
                    if isinstance(e, dict):
                        titles.append(e.get("title", e.get("content", "")) or "")
                line = "[plan] " + " | ".join(t for t in titles if t)
                if line.strip() != "[plan]":
                    self.on_message("text", line)



def _extract_session_id(result) -> str:
    if not result or not isinstance(result, dict):
        return ""
    # hwcloud session/new 响应：顶层 sessionId（实测 acp_<ns>_N）
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    return ""

def _done_result(exit_code, text, session_id, errors, stderr) -> dict:
    return {
        "exit_code": exit_code, "text": text,
        "oc_session_id": session_id, "errors": errors, "stderr": stderr,
    }
