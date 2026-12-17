# -*- coding: utf-8 -*-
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
# ④ 子进程遗言落袋余量：EOF 收口后等 stderr 末行写完的短暂 sleep。
#    0.1s = 2× _EVENT_PUMP_INTERVAL 口径（同模块既有节拍），非实测约束。
_CRASH_TAIL_GRACE = 0.1
# PR #2272 F3：ACP 模式默认数据目录（folder-trust 必须写到 CLI 实际读取的位置）。
# 实测口径（2026-11-27，本机内部 2.02）：无 KERNEL_DATA_DIR 时 kernel 日志与
# opencode.db 均落 ~/.local/share/opencode（XDG_DATA_HOME 可覆盖，与
# usage_collect.py:95 同一约定）——settings.json 同源。~/.codeartsdoer/cli-data
# 是 ndjson/run 模式显式 setdefault 的口径（engine/codearts.py:177），不是 ACP
# 默认读取位置；此前把信任预写落到那里 = 纯净机静默 no-op（架构守护 F3）。
# 显式 KERNEL_DATA_DIR（get_env quirk 6 注入或运维覆盖）优先级最高。
_OPENCODE_DATA_DIRNAME = "opencode"


def _acp_data_dir(env: dict | None) -> str:
    env = env or {}
    if env.get("KERNEL_DATA_DIR"):
        return env["KERNEL_DATA_DIR"]
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, _OPENCODE_DATA_DIRNAME)


class _FolderTrustLock:

    def __init__(self, lock_path: str):
        self._path = lock_path
        self._fh = None

    def __enter__(self):
        self._fh = open(self._path, "w")
        try:
            import fcntl
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        except ImportError:
            try:
                import msvcrt
                _lock = getattr(msvcrt, "LK_LOCK", None)
                _fn = getattr(msvcrt, "locking", None)
                if _lock is None or _fn is None:
                    raise ImportError("msvcrt.locking unavailable")
                self._fh.seek(0)
                _fn(self._fh.fileno(), _lock, 1)
            except (ImportError, OSError) as e:
                log.warning(f"folder-trust lock unavailable, "
                            f"proceeding unlocked: {e}")
        except OSError as e:
            log.warning(f"folder-trust flock failed, proceeding unlocked: {e}")
        return self

    def __exit__(self, *exc):
        if self._fh is None:
            return False
        try:
            import fcntl
            fcntl.flock(self._fh, fcntl.LOCK_UN)
        except (ImportError, OSError):
            try:
                import msvcrt
                _unlock = getattr(msvcrt, "LK_UNLCK", None)
                _fn = getattr(msvcrt, "locking", None)
                if _unlock is not None and _fn is not None:
                    self._fh.seek(0)
                    _fn(self._fh.fileno(), _unlock, 1)
            except (ImportError, OSError):
                pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None
        return False


def _prewrite_folder_trust(data_dir: str, cwd: str) -> None:
    from src.domains.runtime.engine.codearts import write_trust_settings
    os.makedirs(data_dir, exist_ok=True)
    lock_path = os.path.join(data_dir, ".folder-trust.lock")
    with _FolderTrustLock(lock_path):
        write_trust_settings(data_dir, [cwd])


def _custom_provider_keys() -> str:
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
    if not cli_path:
        return False
    from src.domains.runtime.engine.os_adapter import is_gui_desktop_host
    if is_gui_desktop_host("codearts", cli_path):
        # 桌面宿主执行 `acp --help` 只会拉起 GUI 窗口（Issue #6736），能力未知
        # 即不可用；在 spawn 前返回，不进候选缓存。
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


codearts_acp_capable._cache = {}
codearts_acp_capable._warned = set()


def _probe_codearts_acp(cli_path: str) -> dict:
    import time as _time

    if not cli_path:
        return {"status": "fail", "latency": 0, "error": "codearts CLI not found"}
    env = dict(os.environ)
    env.setdefault("CODEARTS_CLI_AK", "dummy")
    env.setdefault("CODEARTS_CLI_SK", "dummy")
    try:
        _probe_dir = _acp_data_dir(env) + "-probe"
        _prewrite_folder_trust(_probe_dir, os.getcwd())
        env["KERNEL_DATA_DIR"] = _probe_dir
    except Exception as e:  # noqa: BLE001 - 信任预写失败不阻断探活，留痕即可
        log.warning(f"codearts-acp probe folder-trust prewrite failed: {e}")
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

        threading.Thread(target=_stderr_reader, daemon=True).start()

        def _reader():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    try:
                        client.handle_line(raw.decode("utf-8", "replace").strip())
                    except Exception:
                        pass
            finally:
                _exit = proc.poll()
                client.notify_eof(
                    f"agent exited early (exit={_exit})"
                    if _exit is not None else "agent stdout closed (EOF)")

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
            _why = " | ".join(x for x in (err, _tail) if x)
            return {"status": "fail", "latency": round(_time.time() - start, 1),
                    "error": f"initialize no response ({_why})"}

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

    name = "codearts-acp"
    binary = "codearts"
    # [P0a A3] ACP 能力钩子：executor.stream_agent 按 callable(acp_backend) 分派
    prompt_via_stdin = False

    def acp_backend(self):
        return self

    @staticmethod
    def _capable_cli_path(find_cli_fn) -> str:
        try:
            from src.domains.runtime.engine.os_adapter import find_cli_candidates
        except Exception:
            return find_cli_fn("codearts")
        for path in find_cli_candidates("codearts"):
            if codearts_acp_capable(path):
                return path
        _hit = find_cli_fn("codearts")
        return _hit or ""

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        # ACP 模式不用 CLI 参数传 prompt；保留接口以兼容 AgentRuntime 契约
        return ["acp"]

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        # 技能目录与 legacy engine/codearts.py get_env 对齐（ACP 子进程同要挂技能）
        from src.kernel.config import SKILLS_DIR
        env.setdefault("DEVOPS_SKILLS_DIR", SKILLS_DIR)
        # quirk 1：ACP 进程级 AK/SK 存在性门禁（真值由凭据注入链覆盖，dummy 保底过闸）
        env.setdefault("CODEARTS_CLI_AK", "dummy")
        env.setdefault("CODEARTS_CLI_SK", "dummy")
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
        # quirk 5：模型 provider 注册链（对齐 legacy engine/codearts.py get_env）。
        # OPENCODE_CONFIG 指向含 provider.opengw 的配置文件 + CUSTOM_PROVIDER_KEYS
        # 放行合并——缺一即 Model not found / 回落华为 maas 打 503（2026-11-27
        # wrapper 退役实测：无这组 env 时 custom-model-loader count=0，会话
        # 回复华为 snap-access 503；11-26 wrapper 时代同 CLI 日志 provider=opengw
        # 200）。KERNEL_CONFIG_DIR 同为 CLI 定位配置目录的锚（缺省回落不稳）。
        env.setdefault("OPENCODE_CONFIG", _MODEL_CONFIG_PATH)
        env.setdefault("KERNEL_CONFIG_DIR",
                       os.path.dirname(_MODEL_CONFIG_PATH))
        # quirk 6：防公网 opencode 库 schema-drift 撞库（2026-11-27 wrapper 退役实测）。
        # 内部版 CLI 默认把 opencode.db 开在 ~/.local/share/opencode/——若该目录
        # 已被公网 26.x 版本建过库（两版本表结构互不认），启动即
        # 'CREATE TABLE workspace ... already exists' 秒炸。公网版卸载不会清它的
        # 数据目录，所以"曾经装过公网版"的机器永远踩。判据 = 默认库文件存在且
        # 本机隔离目录（华为 runtime 包布局 cli-data/）也有库 → 注入隔离
        # KERNEL_DATA_DIR；其余机器（纯净/沙箱）走默认宿主路径零变化。
        # 显式 env 优先（setdefault 语义），运维可强制覆盖。
        if "KERNEL_DATA_DIR" not in env:
            _default_db = os.path.expanduser(
                "~/.local/share/opencode/opencode.db")
            _pkg_cli_data = os.path.expanduser(
                "~/runtime/codearts/cli-data")
            if os.path.exists(_default_db) and os.path.isdir(_pkg_cli_data):
                env["KERNEL_DATA_DIR"] = _pkg_cli_data
        # quirk 4：CLI 定位不依赖 PATH——内部版 runtime 包的标准安装位
        # （~/runtime/codearts/installers/bin/，沙箱外华为包默认解包形态）
        # 与华为包通用安装位（~/.codeartsdoer/installers/）作为 find_cli 的
        # 兜底候选（engine_search_paths）；无 wrapper/PATH 注入的普通机也能
        # 发现引擎（2026-11-27：本地验证机手写 wrapper 退役的前提）。
        return env

    def prepare_env(self, env: dict, cwd: str = "") -> None:
        try:
            _prewrite_folder_trust(_acp_data_dir(env), cwd or os.getcwd())
        except Exception as e:  # noqa: BLE001 - 信任预写失败不阻断任务，留痕即可
            log.warning(f"codearts-acp prepare_env folder-trust failed: {e}")
        return None

    def stream_execute(
        self,
        prompt: str,
        cwd: str,
        session_id: str = "",
        env: dict | None = None,
        max_exec_seconds: int = 600,
        agent_label: str = "",
    ) -> Generator:
        label = f"{agent_label} " if agent_label else ""
        from src.domains.runtime.engine.os_adapter import find_cli as _find_cli

        agent_cmd = self._capable_cli_path(_find_cli) or shutil.which(self.binary + ".cmd")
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
        collected_text: list[str] = []
        # 思考通道聚合（issue #5474 根因）：glm 推理档存在「整轮只出
        # agent_thought_chunk、零个 agent_message_chunk」的轮次——模型把完整
        # 答复起草在思考通道里然后 end_turn，done.text 为空，上游只能落
        #「本轮未生成答复」兜底文案（2026-12-08 grape-8070 实测：任务
        # t_8dffe285e9a4 thinking 140 条 / text 0 条，思考里已含完整目录清单）。
        # collected_thinking 留作 done.text 空轮的兜底素材。
        collected_thinking: list[str] = []

        def _enqueue(evt_type: str, data) -> None:
            with queue_lock:
                event_queue.append((evt_type, data))

        def _on_message(msg_type: str, content) -> None:
            # C-b（PR #2272 第 8 轮 C-b）：text chunk 在转发事件流的同时聚合进
            # collected_text——done.text 是 direct_executor/worker 侧 result_text
            # 的主键（exit_code=0 + text="" + errors=[] 会被当 completed 空文本
            # 上报），与 hermes/hwcloud 同层的聚合口径一致。chunk 是同一条输出
            # 流的连续片段（基类已把 agent_message_chunk 分派成 ("text", chunk)），
            # 按序拼接 "" 即完整原文，不插换行。
            if msg_type == "text":
                collected_text.append(content)
            elif msg_type == "thinking":
                # 同 C-b 口径：思考 chunk 按序聚合（拼接不加换行），
                # 供 done.text 空轮兜底，事件流转发不受影响。
                collected_thinking.append(content)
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
            del stderr_tail[:-20]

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

            client.set_prompt_req_id(client.next_id())
            with client._lock:
                client._pending[client._prompt_req_id] = prompt_done
            client.write_line((json.dumps({
                "jsonrpc": "2.0", "id": client._prompt_req_id,
                "method": "session/prompt",
                "params": {"sessionId": new_session_id,
                           "prompt": [{"type": "text", "text": prompt}]},
            }) + "\n").encode("utf-8"))

            # 事件泵：prompt 结束、子进程 EOF 或超时前持续吐流
            deadline = None
            import time as _t
            deadline = _t.monotonic() + max_exec_seconds
            timed_out = False
            crashed = False
            while True:
                with queue_lock:
                    batch = list(event_queue)
                    event_queue.clear()
                for evt in batch:
                    yield evt
                if prompt_done.is_set():
                    break
                if reader_done.is_set() and proc.poll() is not None:
                    crashed = True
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

            if crashed:
                _t.sleep(_CRASH_TAIL_GRACE)
                _tail = ("".join(stderr_tail)).strip()[:300]
                _exit = proc.poll()
                _why = f"agent process exited early (exit={_exit})"
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": new_session_id,
                    "oc_session_id": new_session_id, "text": "",
                    "stderr": f"{_why}\n{_tail}" if _tail else _why,
                    "errors": [_why],
                })
                return

            stop_reason = prompt_result.get("stopReason", "")
            rc = 0 if stop_reason in ("end_turn", "") else 1
            # C-a（PR #2272 第 8 轮 C-a，seq#559 同型）：stopReason=error 时
            # PromptResponse 的 JSON-RPC error 详情此前被丢弃——errors=[]、
            # stderr=""，消费侧（engine/agent.py）只能拼出空壳失败消息
            # （"(engine reported no error details...)"），排障须登机器复现。
            # acp_client 把 {"stopReason": "error", "result": raw} 传给
            # on_prompt_done，raw["error"]["message"] 即网关/引擎回的真实
            # 原因，done 前补进 errors（截 300 字，与 hwcloud_acp 同口径）。
            done_errors: list[str] = []
            if stop_reason == "error":
                _pr = prompt_result.get("result") or {}
                if isinstance(_pr, dict) and isinstance(_pr.get("error"), dict):
                    _em = _pr["error"].get("message", str(_pr["error"]))[:300]
                    done_errors.append(f"prompt error: {_em}")
                else:
                    done_errors.append("prompt error: engine returned stopReason=error without details")
            full_text = "".join(collected_text)
            # 空轮思考兜底（issue #5474 根因）：end_turn 但零个 text chunk 时，
            # 以思考通道聚合文本作为 done.text——实测该形态下模型已在思考里
            # 起草完整答复（t_8dffe285e9a4：140 条 thinking 拼出完整目录清单），
            # 比落「本轮未生成答复」兜底文案更有用。仅 success 路径生效
            # （stopReason=error 不兜底，让 errors 按实失败语义上报）。
            # 标签（2026-12-08 用户裁定）：固定英文 "thinking:"，不做 i18n、
            # 不加 env 开关；思考在轮末一次性展示（非流式），置于正文位置。
            used_fallback = False
            if not full_text and rc == 0 and collected_thinking:
                full_text = (
                    f"thinking:{os.linesep}{os.linesep}"
                    f"{''.join(collected_thinking)}")
                used_fallback = True
            log.info(
                f"{label}codearts-acp done: stopReason={stop_reason}"
                f" text_chars={len(full_text)}"
                f" thinking_chunks={len(collected_thinking)}"
                f" used_thinking_fallback={used_fallback}")
            # done 契约对齐生产 ACP 形态（aishell/hermes 同层，PR #2272 F1 整改）：
            # exit_code 是 direct_executor/worker 侧的判定主键（worker 缺该键按
            # 「no done event」直接落 failed），oc_session_id 是续聊链路会话号。
            yield ("done", {
                "rc": rc, "exit_code": rc, "session_id": new_session_id,
                "oc_session_id": new_session_id, "text": full_text,
                "stderr": "",
                "stop_reason": stop_reason, "errors": done_errors,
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
