# -*- coding: utf-8 -*-
"""codearts-acp 后端 — 内部版 codearts runtime（2.02 线）的 ACP 接入（P0b 接入样板）。

按 P0a/P0b 目标形态接入（executor.py _stream_acp docstring 认定）：
descriptor（codearts-acp.json）+ 本薄 backend + _BACKENDS 一行注册 +
probe_dispatch impl token 一行 + discover capability token 一行，零 executor
分派核心改动、零名字分支。

版本事实（docs/todo/2026-11-19-codearts-26.11.11-provider-acp.md，实测）：
- 公网 26.x（26.8.8 / 26.11.11）：`codearts acp` 在 BLOCKED_COMMANDS2 被封装层
  硬封禁（KERNEL_APP_TYPE="cli" 编译期字面量），本引擎对它恒 installed=False
  （discover.capability=codearts_acp → codearts_acp_capable 判定）。
- 内部 runtime（包版本 1.0.6，自报 2.02）：ACP stdio JSON-RPC 完整可用——
  initialize → session/new(configOptions: model/mode) → session/update
  (agent_message_chunk / usage_update / state_update) → session/prompt
  (stopReason=end_turn)。与 hermes/hwcloud 同为 stdio 形态，无需 acpws 桥。

quirk 清单（全部收在本模块，不进共享层）：
1. ACP 进程级存在性门禁：CODEARTS_CLI_AK/SK 缺失时 initialize 不会来
   （打印「认证失败，没有设置环境变量…」）——get_env 对二者 setdefault dummy
   （存在性闸门，dummy 可过；真值走 user_credentials → _collect_server_env 注入）。
2. 自定义 provider 注册表闸门：26.11.x / 内部版共用同一机制——不设
   CUSTOM_PROVIDER_KEYS 则 provider 注册表为空，所有任务 Model not found
   （§2/§10.4 双版本实测）。get_env 从 codearts_cli.json 的 provider 键派生
   该值，env CUSTOM_PROVIDER_KEYS 显式指定优先。
3. session/new 已带模型默认值（codearts_cli.json 的 model 字段，
   §10.7 实测 currentValue="opengw/glm-5.3"），无需 session/set_config_option。
4. agent_message_chunk / tool_call 形态与基类 _ACPSimpleClient 默认处理一致
   （content.text / title+rawInput），无需客户端子类；usage_update 基类忽略
   （usage.mode=none，一期不做账本，token 计量后续按 usage_update 轨道补）。

与本文件配套的单测: tests/runtime/test_codearts_acp_engine.py（L1 段，
fake stdio 引擎 + 能力闸门/派生单测）。B7 契约套件 L0 自动纳入本 descriptor。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from typing import Generator

from src.domains.runtime.agents.acp_client import _ACPSimpleClient

log = logging.getLogger("devops-bot")

_MODEL_CONFIG_PATH = os.path.join(
    os.path.expanduser("~"), ".codeartsdoer", "codearts_cli.json"
)

# B2 具名常量（PR #2272 F2 整改 + 第 3 轮 C1 实测替换占位）。
# ① initialize/session-new 的 JSON-RPC 应答等待：30s = 2.5× 冷启动 P95 余量。
#    实测（内部 2.02 真机 /usr/local/bin/codearts，2026-11-26，10 轮冷启动
#    initialize+session/new 端到端）：p50=7.94s / p95=11.70s / max=11.70s。
_ACP_REQUEST_TIMEOUT = 30.0
# ② 深探子进程 kill 后 wait() 收尾等待：5s = 40× 实测 max 余量。
#    实测（同上 10 轮）：max=0.119s、p50=0.064s——kill 后子进程亚秒退出，
#    5s 只作异常兜底（正常路径远早于该值返回）。
_PROC_KILL_WAIT = 5.0
# ③ 事件泵 prompt_done 轮询间隔：0.05s = 同层既有引擎一致口径
#    （aishell_acp.py:502 / hermes_acp.py:739,2181 / hwcloud_acp.py:588，
#    QA 第 4 轮 C1' 裁定对齐，不再独立占位）。
_EVENT_PUMP_INTERVAL = 0.05


def _custom_provider_keys() -> str:
    """从 codearts_cli.json 的 provider 键派生 CUSTOM_PROVIDER_KEYS（§2 闸门）。

    env CUSTOM_PROVIDER_KEYS 显式指定优先；config 读取失败回退空串
    （= 不注册自定义 provider，任务将报 Model not found——探测/日志可诊断，
    不在此猜测默认值掩盖配置缺失）。
    """
    explicit = (os.environ.get("CUSTOM_PROVIDER_KEYS") or "").strip()
    if explicit:
        return explicit
    try:
        with open(_MODEL_CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        providers = cfg.get("provider") or {}
        keys = [k for k in providers.keys() if k and k != "huaweicloud-maas"]
        return ",".join(sorted(keys))
    except Exception:
        return ""


def codearts_acp_capable(cli_path: str) -> bool:
    """discover 防误识别闸门：该 codearts 二进制是否真的放行 `acp` 子命令。

    公网 26.x：`acp` 在 BLOCKED_COMMANDS2，`codearts acp --help` 打印
    `The 'acp' command is not supported.` 且 exit 1 → False；
    内部 2.02：正常打印 usage 且 exit 0 → True。
    判据只看实际行为，不看版本号（§10.6：两版本线参数互斥，版本号不可靠）。

    探测骨架（缓存/负 TTL/env 可调超时/告警去重/显式 utf-8 解码）复用
    cli_capability_probe.run_capability_probe——#1190 已确立口径单源化
    （PR #2272 F7 整改），判据差异只在本函数的 judge 回调里。
    """
    if not cli_path:
        return False

    def _judge(returncode: int, out: str, tail: str) -> tuple[bool, str]:
        if returncode != 0:
            return False, f"exit={returncode}" + (f": {tail}" if tail else "")
        if "not supported" in out:
            return False, ("acp command blocked (public 26.x BLOCKED_COMMANDS2)"
                           + (f": {tail}" if tail else ""))
        return True, ""

    from src.domains.runtime.agents.cli_capability_probe import run_capability_probe
    return run_capability_probe(
        cli_path, ["acp", "--help"], _judge, "codearts-acp",
        cache=codearts_acp_capable._cache, warned=codearts_acp_capable._warned,
    )


codearts_acp_capable._cache = {}    # cli_path -> (monotonic_ts, capable, ttl_used)
codearts_acp_capable._warned = set()  # (cli_path, reason) 告警去重


def _probe_codearts_acp(cli_path: str) -> dict:
    """深探（probe_dispatch impl token=codearts_acp）：initialize + session/new。

    到 session/new 为止 = ACP 通道活 + AK/SK 存在性门已过（dummy 可过）。
    不发 session/prompt——模型调用会打真实网关（dummy AK 下 503 IAM unavailable
    是华为侧正常回包，不是本引擎不健康，§10.2 实测），探活只判通道不判模型。
    """
    import time as _time

    if not cli_path:
        return {"status": "fail", "latency": 0, "error": "codearts CLI not found"}
    env = dict(os.environ)
    env.setdefault("CODEARTS_CLI_AK", "dummy")
    env.setdefault("CODEARTS_CLI_SK", "dummy")
    _kw: dict = {}
    if hasattr(os, "getpgid"):
        _kw["start_new_session"] = True
    start = _time.time()
    proc = None
    try:
        proc = subprocess.Popen(
            [cli_path, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, bufsize=0, **_kw,
        )
        assert proc.stdin is not None and proc.stdout is not None
        client = _ACPSimpleClient(stdin=proc.stdin, stdout=proc.stdout, label="probe-codearts-acp ")
        err_out: list[str] = []

        def _stderr_reader():
            assert proc.stderr is not None
            for raw in proc.stderr:
                err_out.append(raw.decode("utf-8", "replace"))
            # keep last line

        threading.Thread(target=_stderr_reader, daemon=True).start()

        def _reader():
            assert proc.stdout is not None
            for raw in proc.stdout:
                try:
                    client.handle_line(raw.decode("utf-8", "replace").strip())
                except Exception:
                    pass

        threading.Thread(target=_reader, daemon=True).start()

        init, err = client.request("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-probe", "version": "0.1.0"},
            "clientCapabilities": {},
        }, timeout=_ACP_REQUEST_TIMEOUT)
        if err or not init:
            _tail = (err_out[-1].strip() if err_out else "")[:200]
            # AK/SK 存在性门禁的失败文案（§5：exit 0 但打印认证失败）
            if "CODEARTS_CLI_AK" in "\n".join(err_out) or "认证失败" in "\n".join(err_out):
                return {"status": "fail", "latency": round(_time.time() - start, 1),
                        "error": "ACP auth gate: CODEARTS_CLI_AK/SK not set"}
            return {"status": "fail", "latency": round(_time.time() - start, 1),
                    "error": f"initialize no response ({_tail or err})"}

        sess, err = client.request("session/new",
                                  {"cwd": os.getcwd(), "mcpServers": []},
                                  timeout=_ACP_REQUEST_TIMEOUT)
        latency = round(_time.time() - start, 1)
        if err or not (sess or {}).get("sessionId"):
            return {"status": "fail", "latency": latency,
                    "error": f"session/new failed: {err}"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": "ACP initialize + session/new OK"}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "latency": round(_time.time() - start, 1),
                "error": f"timeout ({_ACP_REQUEST_TIMEOUT}s)"}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "CLI not found"}
    except OSError as e:
        # spawn 三态（PR #2272 F5 整改）：资源类 spawn 失败（EMFILE/ENOMEM 等）
        # 单独成态——service.py 认领闸门与 recovery 连续失败告警依赖 spawn_failed
        # 拦截派单（与 probe_dispatch.py ACP 分支同口径，判定统一走 acp_bootstrap）。
        from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
        latency = round(_time.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        return {"status": "fail", "latency": round(_time.time() - start, 1),
                "error": str(e)[:200]}
    finally:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=_PROC_KILL_WAIT)
            except Exception:
                pass


class CodeArtsACPBackend:
    """codearts-acp ACP 后端 — 不走 build_args/parse_output，stream_execute 直 yield 事件。"""

    name = "codearts-acp"
    binary = "codearts"
    prompt_via_stdin = False  # ACP 模式用 JSON-RPC，不用 stdin 传 prompt

    # [P0a A3] ACP 能力钩子：executor.stream_agent 按 callable(acp_backend) 分派
    # 统一 _stream_acp。本 backend 自身就是 ACP 后端 → 返回 self。
    def acp_backend(self):
        return self

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        # ACP 模式不用 CLI 参数传 prompt；保留接口以兼容 AgentRuntime 契约
        return ["acp"]

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        """基础 env：存在性门禁 + provider 注册表闸门（见模块 docstring quirk 1/2）。"""
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        # quirk 1：ACP 进程级 AK/SK 存在性门禁（真值由凭据注入链覆盖，dummy 保底过闸）
        env.setdefault("CODEARTS_CLI_AK", "dummy")
        env.setdefault("CODEARTS_CLI_SK", "dummy")
        # quirk 2：自定义 provider 注册表闸门
        keys = _custom_provider_keys()
        if keys:
            env["CUSTOM_PROVIDER_KEYS"] = keys
        # quirk 3：network-interceptor 禁装契约（对齐 legacy engine/codearts.py get_env）。
        # 内部版 runtime 2.02 的 fetch hook 默认拒绝一切外部域名（仅放行内网 IP 与
        # .huawei.com/.myhuaweicloud.com 后缀）；PLUGIN_ENV=hc 时 runtime 明确跳过
        # interceptor 安装（"hc do not need to setup network interceptor"），
        # OPENCODE_MODE=tui 同为其策略开关。缺这两个变量 → 自定义 provider baseURL
        # 被 NetworkInterceptedError 拦截，拦截文案还会被当模型回复吐回（2026-11-26
        # event 33 实测：无 env 回复即 "Network request blocked: …"，
        # 补齐后同 prompt 真实返回 "ok"）。
        env.setdefault("PLUGIN_ENV", "hc")
        env.setdefault("OPENCODE_MODE", "tui")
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
        """ACP 协议执行，yield (event_type, data) 事件（契约与 aishell/hwcloud 一致）。

        事件：step_start / text / tool_use / tool_finish / tool_result /
        done{rc, exit_code, session_id, oc_session_id, text, stderr,
        stop_reason, errors}（exit_code/oc_session_id 为生产 ACP 契约主键，
        rc 为兼容别名——PR #2272 F1）。
        resume 一期不做（内部版 sessionCapabilities 含 resume，后续按需补）。
        """
        label = f"{agent_label} " if agent_label else ""
        from src.domains.runtime.engine.os_adapter import find_cli as _find_cli

        agent_cmd = _find_cli(self.binary) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}codearts-acp ACP CLI not found in PATH")
            yield ("done", {
                "rc": -1, "exit_code": -1, "text": "", "session_id": session_id,
                "oc_session_id": session_id,
                "errors": ["codearts-acp engine not available: codearts CLI not found in PATH"],
                "stderr": "",
            })
            return

        proc_env = dict(env) if env else os.environ.copy()
        log.info(f"{label}codearts-acp ACP starting: cwd={cwd}")

        _popen_kwargs: dict = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [agent_cmd, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd or ".", env=proc_env, bufsize=0, **_popen_kwargs,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        try:
            from src.domains.runtime.agents.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        _track_proc(proc)

        client = _ACPSimpleClient(stdin=proc.stdin, stdout=proc.stdout, label=label)

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        stderr_tail: list[str] = []
        new_session_id = session_id

        def _enqueue(evt_type: str, data) -> None:
            with queue_lock:
                event_queue.append((evt_type, data))

        def _on_message(msg_type: str, content) -> None:
            _enqueue(msg_type, content)

        def _on_prompt_done(result: dict) -> None:
            prompt_result.update(result or {})
            prompt_done.set()

        client.on_message = _on_message
        client.on_prompt_done = _on_prompt_done

        def _reader():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", "replace").strip()
                    if line:
                        try:
                            client.handle_line(line)
                        except Exception:
                            pass
            finally:
                reader_done.set()

        def _stderr_reader():
            assert proc.stderr is not None
            for raw in proc.stderr:
                stderr_tail.append(raw.decode("utf-8", "replace"))
            del stderr_tail[:-20]  # 末 20 行遗言

        threading.Thread(target=_reader, daemon=True, name="codearts-acp-reader").start()
        threading.Thread(target=_stderr_reader, daemon=True, name="codearts-acp-stderr").start()

        try:
            yield ("step_start", {"message": "ACP session starting"})

            init, err = client.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                "clientCapabilities": {},
            }, timeout=_ACP_REQUEST_TIMEOUT)
            if err or not init:
                _tail = ("".join(stderr_tail)).strip()[:300]
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": session_id,
                    "oc_session_id": session_id, "text": "",
                    "stderr": _tail,
                    "errors": [f"initialize failed: {err or 'no response'}"],
                })
                return

            sess, err = client.request("session/new",
                                       {"cwd": cwd or os.getcwd(), "mcpServers": []},
                                       timeout=_ACP_REQUEST_TIMEOUT)
            if err or not (sess or {}).get("sessionId"):
                _tail = ("".join(stderr_tail)).strip()[:300]
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": session_id,
                    "oc_session_id": session_id, "text": "",
                    "stderr": _tail,
                    "errors": [f"session/new failed: {err or 'no sessionId'}"],
                })
                return
            new_session_id = (sess or {}).get("sessionId") or ""

            # 与 hermes/hwcloud/mock 生产同构：prompt 前手工注册 pending
            #（_handle_response 只对 _pending 中的 id 触发 on_prompt_done）
            client.set_prompt_req_id(client.next_id())
            with client._lock:
                client._pending[client._prompt_req_id] = prompt_done
            client.write_line((json.dumps({
                "jsonrpc": "2.0", "id": client._prompt_req_id,
                "method": "session/prompt",
                "params": {"sessionId": new_session_id,
                           "prompt": [{"type": "text", "text": prompt}]},
            }) + "\n").encode("utf-8"))

            # 事件泵：prompt 结束或超时前持续吐流
            deadline = None  # 由 max_exec_seconds 控制等待，不额外实现
            import time as _t
            deadline = _t.monotonic() + max_exec_seconds
            timed_out = False
            while True:
                with queue_lock:
                    batch = list(event_queue)
                    event_queue.clear()
                for evt in batch:
                    yield evt
                if prompt_done.is_set():
                    break
                if _t.monotonic() > deadline:
                    timed_out = True
                    break
                prompt_done.wait(timeout=_EVENT_PUMP_INTERVAL)

            # 收尾：drain 剩余事件
            with queue_lock:
                batch = list(event_queue)
                event_queue.clear()
            for evt in batch:
                yield evt

            if timed_out:
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": new_session_id,
                    "oc_session_id": new_session_id, "text": "",
                    "stderr": f"prompt timeout ({max_exec_seconds}s)",
                    "errors": ["prompt timeout"],
                })
                return

            stop_reason = prompt_result.get("stopReason", "")
            rc = 0 if stop_reason in ("end_turn", "") else 1
            # done 契约对齐生产 ACP 形态（aishell/hermes 同层，PR #2272 F1 整改）：
            # exit_code 是 direct_executor/worker 侧的判定主键（worker 缺该键按
            # 「no done event」直接落 failed），oc_session_id 是续聊链路会话号。
            yield ("done", {
                "rc": rc, "exit_code": rc, "session_id": new_session_id,
                "oc_session_id": new_session_id, "text": "",
                "stderr": "",
                "stop_reason": stop_reason, "errors": [],
            })
        finally:
            try:
                _safe_terminate(proc, f"{label}codearts-acp")
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                _untrack_proc(proc)
            except Exception:
                pass
