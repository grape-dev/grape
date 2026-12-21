
import os

import stat as _stat

import json

import re

import time

import threading

import subprocess

import shutil

import signal

from typing import Generator

import shlex
import select as _select_mod
from typing import Generator, Protocol, Callable
from src.kernel.config import log
from src.domains.runtime.engine.session_guard import format_session_error as _format_session_error

_bwrap_fail_notified = False

def _note_bwrap_fail_once(message: str) -> None:
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)

def _global_timeout_for(max_exec_seconds: float, env: dict | None = None) -> float:
    _src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
    try:
        _v = float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        _v = 3600.0
    return max(_v, float(max_exec_seconds))

# 「疑似提前结束」标记：模型输出 text 后静默超过文本静默上限、且累计输出里没有收尾记录
# （actions/conclusion）时打上。语义 = 任务被放行（exit 0）但工作可能没做完；
# 平台侧靠这个标记做可见性（src/domains/runtime/engine/service.py::complete_task 会把它落到
# agent_tasks.errors + 事件 result 前缀），不降 failed、不触发重跑。
PREMATURE_END_MARKER = "[PREMATURE_END_TURN]"

def _text_incomplete_timeout_for() -> float:
    try:
        _v = float(os.environ.get("RUNTIME_TEXT_SILENT_TIMEOUT", "300"))
    except Exception:
        _v = 300.0
    return max(_v, 0.0)

def _silent_timeout_for(env: dict | None = None) -> float:
    _silent_src = (env or {}).get("HERMES_SILENT_TIMEOUT") or \
        os.environ.get("HERMES_SILENT_TIMEOUT", "300")
    try:
        return max(float(_silent_src), 0.0)
    except Exception:
        return 300.0

def _init_timeout_for(env: dict | None = None) -> float:
    _src = (env or {}).get("HERMES_INIT_TIMEOUT") or \
        os.environ.get("HERMES_INIT_TIMEOUT", "100")
    try:
        return max(float(_src), 1.0)
    except Exception:
        return 100.0

def _init_retries_for(env: dict | None = None) -> int:
    _src = (env or {}).get("HERMES_INIT_RETRIES") or \
        os.environ.get("HERMES_INIT_RETRIES", "1")
    try:
        return max(int(float(_src)), 0)
    except Exception:
        return 1

class HermesACPBackend:
    name = "hermes"
    binary = "hermes"
    prompt_via_stdin = False


    @property
    def protocol(self) -> str:
        return "acp"

    def pty_wrapper_name(self) -> str | None:
        return "acp_wrapper.py"

    def pty_needs_stdin_payload(self) -> bool:
        return True

    def pty_use_ndjson_common(self) -> bool:
        return False

    def pty_prepare_env(self, env: dict, session_id: str) -> None:
        pass

    def build_remote_invocation(self, prompt: str, session_id: str = "") -> tuple[list[str] | str, str | None]:
        import json as _json
        _init_msg = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        _prompt_msg = _json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {"prompt": prompt}})
        stdin_payload = _init_msg + "\n" + _prompt_msg + "\n"
        return (["hermes", "acp"], stdin_payload)

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env["HERMES_YOLO_MODE"] = "1"
        # 2026-10-28 止血（initialize 100s 超时）：ACP 子进程禁止 pm 懒安装——
        # 隔离 home 里依赖/运行时由 overlay symlink 共享源 home（见
        # _OVERLAY_READONLY_SYMLINK_ENTRIES），本就无需懒装；历史上白名单漏列
        # installs/tools 时 bootstrap 会判"未装完"并在握手前联网重下全套运行时，
        # 远超 HERMES_INIT_TIMEOUT 导致任务超时判死。双保险关闭懒安装。
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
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
        label = f"{agent_label} " if agent_label else ""
        agent_cmd = shutil.which(self.binary) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}hermes ACP CLI not found in PATH")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": ["hermes not found"], "stderr": ""
            })
            return

        import hashlib
        src_home = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
        # 2026-11-20 Windows 修复：symlink 需要 SeCreateSymbolicLinkPrivilege，
        # 普通用户/服务账号默认没有 → overlay 退化整目录复制，而复制出来的 home
        # 缺运行时与已初始化状态，引擎把它当**全新数据根**重新 bootstrap
        # （实测：`Preparing the isolated Hermes runtime… Installing Python
        # dependencies…` 后 ACP reader EOF，任务 0.2 秒即挂）。
        # 非 POSIX 平台直接复用原 HERMES_HOME，不建 overlay：worker 一次只跑一个
        # 任务，state.db 无并发争用，牺牲 per-task 隔离换功能可用。
        _use_overlay = _overlay_supported()
        _shared_home_mode = False
        if _use_overlay:
            _cwd_hash = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
            # 使用当前用户家目录下的缓存目录，避免 /tmp 多用户权限冲突（issue #238）
            _hermes_homes_root = os.path.join(os.path.expanduser("~"), ".cache", "hermes-acp-homes")
            os.makedirs(_hermes_homes_root, exist_ok=True)
            iso_home = os.path.join(_hermes_homes_root, _cwd_hash)
            os.makedirs(iso_home, exist_ok=True)

            _build_notes = _build_overlay_home(iso_home, src_home)
            # issue #439 worker 写前兜底：可写目录必须是真实目录（reparse point 会触发
            # Windows 提权引擎 hermes_dir_acl 拒绝授权）。覆盖存量 home 与构建后竞态。
            ensure_overlay_writable_dirs(iso_home)
            # issue #3904：自检与构建跳过清单同源（_overlay_unusable_reasons）——
            # 构建不产出的条目不再被要求，杜绝「跳过却必需」的 100% 回退。
            _unusable = _overlay_unusable_reasons(iso_home, src_home)
            if _unusable:
                # 三个梯次（symlink/junction/递归复制）都没拼出可用 home 时，
                # 绝不能把残缺目录交给引擎（它会把这里当全新数据根重装自己）。
                # 回退计数 + 梯次/原因进日志：回退本应是 0，任何非 0 都要可定位。
                _fallback_total = _record_overlay_fallback()
                _mark_shared_home_fallback(cwd)
                log.warning(
                    f"{label}ACP_OVERLAY_FALLBACK total={_fallback_total} "
                    f"tier={_overlay_fallback_tier(_build_notes)} "
                    f"reasons={';'.join(_unusable[:6])} "
                    f"build_notes={';'.join(_build_notes[:6])} — "
                    f"hermes ACP: overlay home unusable — falling back to "
                    f"shared HERMES_HOME={src_home} (hermes tasks serialized)")
                _remove_overlay_tree(iso_home)
                iso_home = src_home
                _use_overlay = False
                _shared_home_mode = True
            elif _build_notes:
                # 可用但有降级（如 symlink 失败退 junction/复制）：留 INFO 备查，
                # 不加 WARNING —— 复制出来的资产仍可用，不该逐任务告警。
                log.info(f"{label}ACP_OVERLAY_DEGRADED notes={';'.join(_build_notes[:6])}")
        else:
            iso_home = src_home
            _shared_home_mode = True

        _locked = False
        if _shared_home_mode:
            # 共享 HERMES_HOME 的 state.db 是单文件：并发 hermes 任务会抢 SQLite
            # 写锁（database is locked / EOF）。worker 通常串行跑任务，这里加锁
            # 只是保证并发上限为 1，不是性能瓶颈。
            _SHARED_HOME_LOCK.acquire()
            _locked = True

        # Issue #3773：在拉起 hermes 子进程之前治理 state.db，避免 VACUUM 与
        # 运行中的引擎抢写锁。清理成功则保留 session_id 走 resume；仅清理失败 /
        # 清理后仍超阈值（已归档重建）才放弃 resume。
        _skip_resume = False
        _state_db_health = None
        if session_id:
            _state_db_health, _skip_resume = _check_state_db_before_resume(
                iso_home, session_id, label=label, shared_home_mode=_shared_home_mode)
            if _skip_resume:
                session_id = ""

        proc_env = dict(env) if env else os.environ.copy()
        proc_env["HERMES_HOME"] = iso_home
        proc_env["HERMES_YOLO_MODE"] = "1"

        log.info(f"{label}hermes ACP starting: HERMES_HOME={iso_home} cwd={cwd}")

        _popen_kwargs = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        # 组件2：文件系统隔离（issue #500：GRAPE_AGENT_SANDBOX 关闭时先短路，
        # 不进入 sandbox 导入/包装/告警路径，杜绝 wrap failed 刷屏噪音。
        # 直接读 src.kernel.config（与 sandbox_enabled() 同语义），规避 sandbox 模块
        # 自身导入损坏时短路失效）
        _acp_cmd = [agent_cmd, "acp"]
        try:
            from src.kernel.config import GRAPE_AGENT_SANDBOX as _sbx_on
        except Exception:
            _sbx_on = False
        if _sbx_on:
            try:
                from src.domains.runtime.agents.sandbox import build_bwrap_cmd
                _wrap = build_bwrap_cmd(cwd, backend_name="hermes")
                if _wrap:
                    _acp_cmd = _wrap + _acp_cmd
                    log.info(f"{label}hermes ACP sandboxed via bwrap (cwd={cwd})")
            except Exception as _bw_e:
                _note_bwrap_fail_once(
                    f"{label}hermes ACP bwrap wrap failed, running unsandboxed: {_bw_e}")

        proc = subprocess.Popen(
            _acp_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=proc_env, bufsize=0, **_popen_kwargs
        )

        try:
            from src.domains.runtime.engine.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        # issue #416：stderr 尾采环形缓冲（崩溃栈在末尾，仅保留末尾 ≥2000 字节）
        try:
            from src.domains.runtime.agents.executor import _StderrTailBuffer, _stderr_tail_bytes_for
        except ImportError:
            _StderrTailBuffer = None  # type: ignore[assignment]
            _stderr_tail_bytes_for = None  # type: ignore[assignment]
        if _StderrTailBuffer is not None:
            _stderr_tail = _StderrTailBuffer(_stderr_tail_bytes_for(env))
        else:
            _stderr_tail = None

        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        _res = TaskResourceStack(task_id="", cwd=cwd)
        if _use_overlay:
            _res.track_overlay(iso_home)
        _res.track_proc(proc)

        collected_text = []
        new_session_id = session_id
        error_events = []

        # chat 任务完成检测参数（优化：降低 idle 超时，加快响应）：
        # _CHAT_STABLE_SECONDS: 首次有 text 后至少等 N 秒（给 hermes 时间输出完整回复）
        # _CHAT_IDLE_SECONDS: 最后一条 text 后连续 N 秒无新 text → 认为输出完
        # 优化前：15+10=25s 总延迟；优化后：3+5=8s 总延迟
        _CHAT_STABLE_SECONDS = 3
        _CHAT_IDLE_SECONDS = 5
        _chat_first_text_time = 0.0
        _chat_last_text_time = 0.0
        _is_chat_task = False
        if env:
            _evt = env.get("DEVOPS_EVENT_TYPE", "") or ""
            _ag = env.get("AGENT_NAME", "") or ""
            _is_chat_task = (_evt == "chat") or ("chat" in _ag.lower())

        client = _HermesACPSimpleClient(
            stdin=proc.stdin,
            stdout=proc.stdout,
            label=label,
            on_message=lambda msg_type, content: None,
        )

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        prompt_error: str = ""

        _text_buf = []
        _think_buf = []
        _BUF_MAX = 200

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
                            log.info(f"{label}hermes ACP chat task text stable for {_CHAT_IDLE_SECONDS}s, assuming done")
                            prompt_result["stopReason"] = "end_turn"
                            prompt_done.set()
            elif msg_type == "thinking":
                _think_buf.append(content)
                if "\n" in content or sum(len(s) for s in _think_buf) >= _BUF_MAX:
                    _flush_thinking()
            elif msg_type == "tool_use":
                _flush_text()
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
                while True:
                    if _sys.platform == "win32":
                        # Windows 无 fcntl/O_NONBLOCK：bufsize=0 时 proc.stdout 是 FileIO，
                        # 用 read(4096) 读「已 flush 的字节」（读多少算多少、不要求完整行），
                        # 避免 readline 在 hermes 输出不带换行的尾行时阻塞挂死。
                        try:
                            chunk = proc.stdout.read(4096)
                        except OSError:
                            continue
                    else:
                        # Linux: select 轮询 + 非阻塞 read 批量读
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
                        if proc.poll() is not None:
                            break
                        continue
                    _read_buf += chunk
                    while b"\n" in _read_buf:
                        line, _read_buf = _read_buf.split(b"\n", 1)
                        line_str = line.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            client.handle_line(line_str)
                        except Exception as e:
                            log.warning(f"{label}hermes ACP handle_line error: {e}")
            except Exception as e:
                log.warning(f"{label}hermes ACP reader exception: {e}")
            finally:
                reader_done.set()
                log.info(f"{label}hermes ACP reader EOF")

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        def _stderr_reader():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    if _stderr_tail is not None:
                        _stderr_tail.append(line.decode("utf-8", errors="replace"))
            except Exception:
                pass
        stderr_thread = threading.Thread(target=_stderr_reader, daemon=True)
        stderr_thread.start()

        def _stderr_text() -> str:
            return _stderr_tail.text() if _stderr_tail is not None else ""

        try:
            # ── 1. initialize 握手（issue #416/T6：超时 HERMES_INIT_TIMEOUT 可配置
            #    + 超时/失败按 HERMES_INIT_RETRIES 重试，冷启动慢可自愈）──
            _INIT_TIMEOUT = _init_timeout_for(env)
            _INIT_RETRIES = _init_retries_for(env)
            init_result, init_err = None, None
            for _init_attempt in range(_INIT_RETRIES + 1):
                init_result, init_err = client.request("initialize", {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                    "clientCapabilities": {},
                }, timeout=_INIT_TIMEOUT)
                if not init_err:
                    break
                _proc_rc = proc.poll()
                if _proc_rc is not None:
                    # 进程已死：重试无意义，带退出码 + stderr 尾巴直接失败（E7 可诊断）
                    init_err = (f"initialize failed: {init_err} "
                                f"(hermes exited rc={_proc_rc})")
                    break
                if _init_attempt < _INIT_RETRIES:
                    log.warning(f"{label}hermes ACP initialize attempt "
                                f"{_init_attempt + 1}/{_INIT_RETRIES + 1} failed: "
                                f"{init_err}, retrying (timeout={_INIT_TIMEOUT:.0f}s)")
            if init_err:
                error_events.append(init_err)
                try:
                    stderr_thread.join(timeout=2)
                except Exception:
                    pass
                yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                return

            log.info(f"{label}hermes ACP initialized")

            yield ("step_start", "Step 1 started (session: ACP)")
            cwd_arg = cwd if cwd else "."
            if session_id:
                # _skip_resume=True 时上游已把 session_id 置空，这里只可能是 resume；
                # resume 失败才回落 session/new（死分支 _skip_resume 已删除）。
                result, err = client.request("session/resume", {
                    "cwd": cwd_arg, "sessionId": session_id, "mcpServers": [],
                }, timeout=100)
                if err:
                    log.warning(f"{label}hermes ACP resume {session_id[:12]}... failed: {err}, creating new")
                    result, err = client.request("session/new", {
                        "cwd": cwd_arg, "mcpServers": [],
                    }, timeout=100)
                    if err:
                        error_events.append(_format_session_error("session/new", err))
                        yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                        return
                    new_session_id = _extract_session_id(result) or ""
                else:
                    new_session_id = _extract_session_id(result)
                    if not new_session_id:
                        log.warning(
                            f"{label}hermes ACP resume {session_id[:12]}... returned no session id "
                            f"(session missing/expired), creating new")
                        result, err = client.request("session/new", {
                            "cwd": cwd_arg, "mcpServers": [],
                        }, timeout=100)
                        if err:
                            error_events.append(_format_session_error("session/new", err))
                            yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                            return
                        new_session_id = _extract_session_id(result) or ""
            else:
                result, err = client.request("session/new", {
                    "cwd": cwd_arg, "mcpServers": [],
                }, timeout=100)
                if err:
                    error_events.append(_format_session_error("session/new", err))
                    yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                    return
                new_session_id = _extract_session_id(result) or ""
            log.info(f"{label}hermes ACP session: {new_session_id[:12]}...")

            with client._lock:
                for _pid in list(client._pending.keys()):
                    client._pending.pop(_pid, None)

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
            # 工具静默超时（HERMES_SILENT_TIMEOUT env 可调，默认 300s）：
            # 与 hwcloud_acp RUNTIME_TOOL_SILENT_TIMEOUT 同模式——任务级 env 注入
            # （src/domains/runtime/engine/agent.py _execute_task 按 agent_type setdefault，coding/qa=1200s）。
            _SILENT_TIMEOUT = _silent_timeout_for(env)
            _TEXT_SILENT_TIMEOUT = 60
            _TEXT_INCOMPLETE_TIMEOUT = _text_incomplete_timeout_for()
            _GLOBAL_TIMEOUT = _global_timeout_for(max_exec_seconds, env)
            _last_event_type = ""
            _timeout_secs = None
            _rec_check_n = -1
            _rec_ok = False
            _silent_wait_logged = False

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

                if prompt_done.is_set():
                    break

                # hermes 进程退出但没发 PromptResponse → 兼容性兜底
                if reader_done.is_set() and not prompt_done.is_set():
                    if collected_text:
                        log.info(f"{label}hermes ACP reader EOF with {len(collected_text)} text chunks, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    _rc_early = proc.poll()
                    error_events.append(
                        f"hermes exited rc={_rc_early if _rc_early is not None else 'unknown'} "
                        f"before prompt completed")
                    break

                # text 后静默：不再直接判完成——静默只决定「还要不要等」，
                #   「算不算完成」必须由证据决定（见 _has_completion_record / PromptResponse）。
                #   ① 累计输出里已有收尾记录（actions + conclusion）→ 判完成（response 丢失）；
                #   ② 无证据 → 继续等到 _TEXT_INCOMPLETE_TIMEOUT（默认 300s，与 tool 静默对齐），
                #      到点按「疑似提前结束」收尾（exit 0 + 标记，不冒充干净完成）。
                #   非 text 事件（tool/reasoning）后的静默维持原语义：超时终止（exit -1）。
                elapsed_silent = time.time() - _last_activity
                if _last_event_type == "text" and elapsed_silent > _TEXT_SILENT_TIMEOUT:
                    if len(collected_text) != _rec_check_n:
                        _rec_check_n = len(collected_text)
                        _rec_ok = _rec_ok or _has_completion_record(collected_text)
                    if _rec_ok:
                        log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, "
                                 f"completion record detected, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    if elapsed_silent > _TEXT_INCOMPLETE_TIMEOUT:
                        log.warning(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text without "
                                    f"completion record (actions/conclusion), premature end "
                                    f"(no forced kill; task will report incomplete)")
                        prompt_result["stopReason"] = "premature_end"
                        break
                    if not _silent_wait_logged:
                        _silent_wait_logged = True
                        log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, "
                                 f"no completion record yet, waiting up to "
                                 f"{_TEXT_INCOMPLETE_TIMEOUT:.0f}s (model may be generating a large tool call)")
                elif elapsed_silent > _SILENT_TIMEOUT:
                    log.warning(f"{label}hermes ACP silent {elapsed_silent:.0f}s, timeout")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _SILENT_TIMEOUT
                    break

                # 全局超时（#282：对齐外层 RUNTIME_TASK_TIMEOUT，默认 3600s）
                if time.time() - _global_start > _GLOBAL_TIMEOUT:
                    _gt_src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
                    _gt_src_txt = f"env RUNTIME_TASK_TIMEOUT={_gt_src}" if _gt_src else "default 3600s"
                    log.warning(f"{label}hermes ACP global timeout ({_GLOBAL_TIMEOUT:.0f}s, {_gt_src_txt}) exceeded")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _GLOBAL_TIMEOUT
                    break

                time.sleep(0.05)

            _flush_text()
            _flush_thinking()

            stop_reason = prompt_result.get("stopReason", "")
            log.info(f"{label}hermes ACP done: stopReason={stop_reason}")

            # Issue #6128：prompt 是 fire-and-forget，错误应答不走 request()，
            # _pending_errors 没有自动 pop 点；收尾统一消费，并在 stopReason=error
            # 时把 result.error / turn_end error / pending 错误写入 error_events。
            _pending_prompt_errors = _consume_pending_prompt_errors(client, label)
            if stop_reason == "error":
                for _pe in _prompt_error_events(prompt_result, _pending_prompt_errors):
                    if _pe not in error_events:
                        error_events.append(_pe)
            elif _pending_prompt_errors:
                log.warning(f"{label}hermes ACP prompt errors arrived without error stop: "
                            f"{_pending_prompt_errors[:2]}")

            # issue #727：PromptResponse result.usage 直报——治本路径，喂事件流
            # （("usage", {...})），由调用方（worker/主控）转给 UsageCollector.feed；
            # state.db 读取只做兜底（缺表降级见 usage_collect._hermes_rows）。
            _usage_rec = _extract_prompt_usage(prompt_result.get("result"))
            if _usage_rec is not None:
                log.info(f"{label}hermes ACP prompt usage: {json.dumps(_usage_rec, ensure_ascii=False)}")
                yield ("usage", _usage_rec)

            # Issue #494：超时失败显式归因（与 hwcloud_acp 同口径）——stopReason=timeout
            # 时 stderr/errors 常为空，补「执行超时（Ns）」文案进 errors。
            if stop_reason == "timeout" and not error_events:
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                error_events.append(timeout_error_text(
                    _timeout_secs if _timeout_secs is not None else _GLOBAL_TIMEOUT,
                    "hermes ACP stopReason=timeout"))

            yield ("step_finish", f"Step 1 done (stopReason={stop_reason})")

            # 消费残留事件
            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            try:
                proc.stdin.close()
            except Exception:
                pass

            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _safe_terminate(proc, f"{label}hermes ACP")

            reader_thread.join(timeout=3)

            # 消费残留事件
            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            stderr_output = _stderr_text()

            if stop_reason == "end_turn" and not error_events:
                exit_code = 0
            elif stop_reason == "premature_end":
                # 无收尾记录即静默收尾：按「疑似提前结束」放行（exit 0 + 标记）。
                # 不判 -1：避免把「模型长停顿被截断」当成引擎故障触发整任务重跑
                #（重跑需幂等约束，见 docs/weekly-07/hermes-acp-premature-endturn-fix-design.md）。
                error_events.append(
                    f"{PREMATURE_END_MARKER} 模型输出后静默超过文本静默上限仍无收尾记录"
                    "（actions/conclusion），疑似提前结束；工作可能未做完")
                exit_code = 0
            elif stop_reason == "timeout":
                exit_code = -1
            elif stop_reason == "error":
                exit_code = -1
            elif stop_reason == "refusal":
                error_events.append(
                    f"ACP refused the request (stopReason=refusal, session={new_session_id[:12]}...): "
                    "the session does not exist or the engine rejected it; no output produced")
                exit_code = -1
            elif error_events:
                exit_code = proc.returncode if proc.returncode is not None else -1
            else:
                exit_code = 0

            # issue #416（E7）：失败结果 errors 必须带退出码，不再为空；
            # 成功（含疑似提前结束放行）不追加，避免污染正常收尾。
            if exit_code != 0 and not any("hermes exited" in _e for _e in error_events):
                _rc_final = proc.returncode if proc.returncode is not None else -1
                error_events.append(f"hermes exited rc={_rc_final}")

            full_text = "\n".join(collected_text)
            if _detect_structured_output(full_text):
                _fixed = _robust_join_json(collected_text)
                if _fixed and _detect_structured_output(_fixed):
                    full_text = _fixed
            elif _detect_findings_block(full_text):
                _fixed = _robust_join_findings(collected_text)
                if _fixed and _detect_findings_block(_fixed):
                    full_text = _fixed
            # 疑似提前结束：把标记落到 result_text（events.result 只取前 200 字符，
            # 平台侧可见性补强见 P1；此处保证工单/任务详情能看到「没走到收尾」）。
            if stop_reason == "premature_end":
                full_text = (full_text.rstrip() +
                             f"\n\n{PREMATURE_END_MARKER} 引擎在模型输出后静默 "
                             f"{int(_TEXT_INCOMPLETE_TIMEOUT)}s 未检测到收尾记录"
                             "（actions/conclusion），按疑似提前结束收尾；"
                             "该任务的工作可能未完成，续做需带幂等约束（不要重做已完成部分）。")

            yield ("done", {
                "exit_code": exit_code,
                "text": full_text,
                "oc_session_id": new_session_id,
                "errors": error_events,
                "stderr": stderr_output,
                "backend": "hermes",
                "self_reported_error": stop_reason == "error",
            })

        except Exception as e:
            log.error(f"{label}hermes ACP exception: {e}", exc_info=True)
            error_events.append(str(e))
            yield ("done", {
                "exit_code": -1, "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events, "stderr": _stderr_text(),
            })
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                _safe_terminate(proc, f"{label}hermes ACP")
            _res.dispose(kill_procs=False, keep_overlays=True)
            try:
                if _locked:
                    _SHARED_HOME_LOCK.release()
            except (NameError, RuntimeError) as _le:
                log.debug(f"{label}hermes ACP: shared-home lock release skipped: {_le}")

# ═══════════════ [P0-1/A5] ACP 客户端单源化（2026-11-13 spec）═══════════════
# 机制（transport/pending/生命周期/收线分派）迁至 acp_client.py；本文件只保留
# hermes 引擎 quirk（issue #976 工具入参增强解析 + 占位事件），在薄子类覆写。
from src.domains.runtime.agents.acp_client import (  # noqa: F401
    _ACPSimpleClient as _ACPSimpleClientBase,
    PipeTransport,
    _UPDATE_TYPE_MAP,
    _normalize_update_type,
    _tool_name_from_title,
)


class _HermesACPSimpleClient(_ACPSimpleClientBase):

    def _process_tool_call(self, update: dict):
        tool_call_id = update.get("toolCallId", "")
        name = update.get("name", "")
        title = update.get("title", "")
        raw_input = _extract_tool_call_input(update)
        tool_name = _tool_name_from_title(title) or name
        if tool_name:
            self.on_message("tool_use", {"tool": tool_name, "input": raw_input,
                                         "tool_call_id": tool_call_id})
            if tool_call_id:
                self._tool_use_ids.add(tool_call_id)
        else:
            # issue #976：name/title 皆解析不到时不静默丢弃，产出占位 tool_use 事件，
            # 消费方（任务日志 /api/task-logs/{id}/messages）可感知缺口。
            self.on_message("tool_use", {"tool": "unknown", "input": raw_input,
                                         "title": title or "",
                                         "tool_call_id": tool_call_id})
            if tool_call_id:
                self._tool_use_ids.add(tool_call_id)

    def _tool_input_from_update(self, update: dict) -> dict:
        return _extract_tool_call_input(update)



_TOOL_INPUT_MAX_BYTES = int(os.environ.get("HERMES_TOOL_INPUT_MAX_BYTES") or 262144)

def _extract_tool_call_input(update: dict) -> dict:
    for key in ("rawInput", "input", "parameters"):
        val = update.get(key)
        if isinstance(val, dict) and val:
            return _clip_tool_input(val)
        if isinstance(val, str) and val.strip():
            try:
                parsed = json.loads(val)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict) and parsed:
                return _clip_tool_input(parsed)
    return _clip_tool_input(_input_from_content_blocks(update.get("content")))

def _input_from_content_blocks(content) -> dict:
    if not isinstance(content, list):
        return {}
    edits: list[dict] = []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type", "")
        if btype == "diff":
            edit = {"path": str(block.get("path") or "")}
            if block.get("oldText") is not None:
                edit["old"] = block.get("oldText")
            edit["new"] = block.get("newText") or ""
            edits.append(edit)
        elif btype == "text" and block.get("text"):
            texts.append(str(block["text"]))
    if len(edits) == 1:
        edit = edits[0]
        if "old" in edit:
            return {"path": edit["path"], "old": edit["old"], "new": edit["new"]}
        return {"path": edit["path"], "content": edit["new"]}
    if len(edits) > 1:
        return {"edits": edits}
    if texts:
        return {"text": "\n".join(texts)}
    return {}

def _clip_tool_input(inp: dict) -> dict:
    import hashlib as _hashlib
    try:
        payload = json.dumps(inp, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = str(inp)
    raw = payload.encode("utf-8", errors="replace")
    if len(raw) <= _TOOL_INPUT_MAX_BYTES:
        return inp
    digest = _hashlib.sha256(raw).hexdigest()[:16]
    return {
        "truncated": True,
        "original_bytes": len(raw),
        "sha256_prefix": digest,
        "preview": payload[:2048],
    }

def _extract_session_id(result) -> str:
    if not result or not isinstance(result, dict):
        return ""
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    meta = result.get("_meta", {})
    if isinstance(meta, dict):
        hp = meta.get("hermes", {}).get("sessionProvenance", {})
        if isinstance(hp, dict):
            sid = hp.get("acpSessionId") or hp.get("currentHermesSessionId")
            if sid:
                return sid
    return ""


def _extract_prompt_usage(result) -> dict | None:
    if not isinstance(result, dict):
        return None
    usage = result.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}
    try:
        from src.domains.insight.public import normalize_tokens
        _n = normalize_tokens(usage)
        tok = {
            "input": _n.get("input_tokens", 0),
            "output": _n.get("output_tokens", 0),
            "cache_read": _n.get("cache_read_tokens", 0),
            "cache_write": _n.get("cache_write_tokens", 0),
            "reasoning": _n.get("reasoning_tokens", 0),
        }
    except Exception:
        # 归一化器不可用时退化为常见 snake/camel 键的手工解析
        # （camelCase 别名与 _TOKEN_FIELDS 同族：hermes v0.19.0 PromptResponse，
        #  探针箱实测 2026-11-27）
        for canon, aliases in (
            ("input", ("input_tokens", "input", "prompt_tokens", "inputTokens")),
            ("output", ("output_tokens", "output", "completion_tokens", "outputTokens")),
            ("cache_read", ("cache_read_tokens", "cache_read", "cachedReadTokens")),
            ("cache_write", ("cache_write_tokens", "cache_write", "cachedWriteTokens")),
            ("reasoning", ("reasoning_tokens", "reasoning", "thoughtTokens")),
        ):
            for a in aliases:
                v = usage.get(a)
                if isinstance(v, (int, float)) and v > 0:
                    tok[canon] = int(v)
                    break
    if not any(tok.values()):
        # usage dict 存在却提取全零 = 键名漂移信号（数据在、解析没跟上）。
        # 云沙箱 hermes 路径 state.db 设计上不导出（WAL），直报是唯一通道，
        # 这里静默返回 None 会让该引擎用量静默 0 落账（PR !2367 E2E 发现）。
        log.warning(f"hermes ACP prompt usage present but extracted all-zero "
                    f"(keys={sorted(str(k) for k in usage.keys())[:8]}) — key drift?")
        return None
    model = str(usage.get("model") or result.get("model") or "")
    provider = str(usage.get("provider") or result.get("provider") or "")
    rec = dict(tok)
    rec["model"] = model
    rec["provider"] = provider
    return rec


def _has_completion_record(chunks: list) -> bool:
    if not chunks:
        return False
    window = chunks[-40:]
    for candidate in ("\n".join(window), _robust_join_json(window)):
        if not candidate:
            continue
        m = re.search(r'\{\s*"actions', candidate)
        if not m:
            continue
        try:
            obj, _end = json.JSONDecoder(strict=False).raw_decode(candidate[m.start():])
        except Exception:
            continue
        if isinstance(obj, dict):
            keys = {str(k).strip(): v for k, v in obj.items()}
            if keys.get("actions") and keys.get("conclusion"):
                return True
    return False

def _detect_structured_output(text: str) -> bool:
    if not text:
        return False
    compact = re.sub(r'\s+', '', text)
    return '"actions"' in compact and '"conclusion"' in compact and '"issue_summary"' in compact

def _detect_findings_block(text: str) -> bool:
    if not text:
        return False
    compact = re.sub(r'\s+', '', text)
    return '"summary"' in compact and '"findings"' in compact

_KNOWN_JSON_FIELDS = ("actions", "conclusion", "artifacts", "next_step", "issue_summary")

_FINDINGS_JSON_FIELDS = ("summary", "findings", "id", "title", "severity",
                         "category", "description", "suggested_assignee", "suggested_skill")

def _robust_join_json(chunks: list) -> str:
    full = "\n".join(chunks)
    m = re.search(r'\{\s*"actions"', full)
    if not m:
        return full
    start = m.start()
    json_part = full[start:]
    for marker in ('[PREMATURE_END_TURN]', '\n---', '\n\n['):
        idx = json_part.rfind(marker)
        if idx > 0:
            json_part = json_part[:idx]
    for field in _KNOWN_JSON_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in json_part:
                json_part = json_part.replace(broken, field)
    json_part = _fix_json_newlines(json_part)
    json_part = _ensure_closed(json_part)
    return full[:start] + json_part

def _robust_join_findings(chunks: list) -> str:
    full = "\n".join(chunks)
    m = re.search(r'\{\s*"summary"', full)
    if not m:
        return full
    start = m.start()
    json_part = full[start:]
    for marker in ('-->', '--\n>', '\n---', '\n\n['):
        idx = json_part.rfind(marker)
        if idx > 0:
            json_part = json_part[:idx]
    for field in _FINDINGS_JSON_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in json_part:
                json_part = json_part.replace(broken, field)
    json_part = _fix_json_newlines(json_part)
    json_part = _ensure_closed(json_part)
    return full[:start] + json_part

def _fix_json_newlines(json_str: str) -> str:
    result = []
    in_string = False
    escape = False
    for ch in json_str:
        if escape:
            result.append(ch)
            escape = False
            continue
        if ch == '\\':
            result.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            result.append(ch)
            continue
        if ch == '\n':
            if in_string:
                result.append('\\n')
            continue
        result.append(ch)
    return "".join(result)

def _ensure_closed(json_str: str) -> str:
    s = json_str.rstrip()
    if s.endswith('}'):
        return s
    depth = 0
    in_string = False
    escape = False
    for ch in s:
        if escape:
            escape = False
            continue
        if ch == '\\':
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
    if depth > 0:
        s += '}' * depth
    return s

def _done_result(exit_code, text, session_id, errors, stderr) -> dict:
    return {
        "exit_code": exit_code, "text": text,
        "oc_session_id": session_id, "errors": errors, "stderr": stderr,
    }


# Issue #6128：ACP PromptResponse 的引擎错误载荷截断上限（与 hwcloud/codearts
# 的 prompt error 口径一致），防止 provider 返回超大 error.data 撑爆 error_events。
_PROMPT_ERROR_MAX_CHARS = 300


def _extract_prompt_error_detail(payload, limit: int = _PROMPT_ERROR_MAX_CHARS) -> str:
    if isinstance(payload, str):
        return payload.strip()[:limit]
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or ""
        data = err.get("data")
        text = str(msg or err)
        if data and "data=" not in text:
            text += f" (data={data})"
        return text[:limit]
    if isinstance(err, str) and err.strip():
        return err.strip()[:limit]
    update = payload.get("update")
    if isinstance(update, dict) and update is not payload:
        detail = _extract_prompt_error_detail(update, limit)
        if detail:
            return detail
    for key in ("error_message", "errorMessage", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:limit]
    return ""


def _prompt_error_events(prompt_result, pending_errors=None,
                         limit: int = _PROMPT_ERROR_MAX_CHARS) -> list[str]:
    result = (prompt_result or {}).get("result") if isinstance(prompt_result, dict) else None
    texts: list[str] = []
    for payload in (result, prompt_result):
        detail = _extract_prompt_error_detail(payload, limit)
        if detail:
            texts.append(f"prompt error: {detail}"[:limit])
    for pending in (pending_errors or []):
        detail = str(pending or "").strip()
        if detail:
            texts.append(f"prompt error: {detail}"[:limit])
    out: list[str] = []
    for text in texts:
        if text and text not in out:
            out.append(text)
    if not out and isinstance(prompt_result, dict) \
            and prompt_result.get("stopReason") == "error":
        out.append("prompt error: engine returned stopReason=error without details")
    return out


def _consume_pending_prompt_errors(client, label: str) -> list[str]:
    """收尾消费 pending 错误（Issue #6128）是辅助能力，client 与 acp_client 版本
    不一致时会缺该方法（Issue #6650）；缺失即跳过并留 warning，不因此把正文已
    执行完成的任务判为 exit_code=-1。"""
    consume = getattr(client, "consume_pending_errors", None)
    if consume is None:
        log.warning(f"{label}hermes ACP client {type(client).__module__}."
                    f"{type(client).__name__} lacks consume_pending_errors; "
                    f"skip pending error consumption")
        return []
    return list(consume() or [])


def _check_state_db_before_resume(iso_home: str, session_id: str, label: str = "",
                                  shared_home_mode: bool = False):
    from src.domains.runtime.engine.context_compaction import check_state_db_size
    from src.domains.runtime.engine.state_db_maintenance import record_resume_skipped

    protect = [session_id] if session_id else None
    health = check_state_db_size(iso_home, protect_session_ids=protect)
    if health.skip_resume:
        log.warning(
            f"{label}ACP_RESUME_SKIPPED reason={health.reason or 'unknown'} "
            f"db={health.db_path} bytes={health.after_bytes} "
            f"mode={'shared' if shared_home_mode else 'isolated'} "
            f"hermes ACP state.db too large, skipping resume to avoid context overflow"
        )
        record_resume_skipped(health.reason or "unknown")
        return health, True
    return health, False

_OVERLAY_WRITABLE_DIRS = frozenset({
    "cron", "sessions", "logs", "log", "cache", "tmp", "temp",
    "memories", "history", "backups", "output", "outputs", "data",
})

_OVERLAY_LOCK_FILES = frozenset({
    "processes.json", ".port-locks", "gateway.pid", "hermes.pid",
})

# 只读共享资产：保留 symlink（Linux 不回归；symlink 失败降级复制）
_OVERLAY_READONLY_SYMLINK_ENTRIES = frozenset({
    "skills", "plugins", "venv", "assets", "themes", "prompts",
    # hermes 自管运行时（只读共享，引擎不写）：
    # installs/ 依赖环境代际、tools/ 托管 Python/node/chromium、bin/ uv/tirith、
    # lsp/ 语言服务器、huaweicloud-plugins/ 插件源码。
    # 2026-10-28 修复（initialize 100s 超时根因）：#439 白名单漏列这几个目录时，
    # 它们落"未知目录→真实空目录"兜底，隔离 home 里 installs/tools 为空 →
    # hermes bootstrap 判"安装未完成"→ 每次冷启动联网重下全套运行时
    # （几百 MB，国内网络下载远超 HERMES_INIT_TIMEOUT=100s）→ 任务超时判死；
    # 且每个 home 各下各的，磁盘按 2G/home 炸。归入 symlink 后共享源 home 一份，
    # 启动恢复秒级。
    "installs", "tools", "bin", "lsp", "huaweicloud-plugins",
    # profiles/：Hermes 多 profile 目录（每个 profile 的 skills/plugins/config）。
    # issue #3904：历史上它被列进构建跳过清单，却又在自检必需清单里 →
    # 共享 home 一有 profiles/ 就 100% 回退共享 home（任务串行 + state.db 1GB）。
    # 归入只读共享资产：Linux symlink、Windows junction、都失败时有界复制，
    # 三梯次任一产出都能让自检的「存在且非空」通过。
    "profiles",
})

_OVERLAY_RUNTIME_SYMLINK_DIRS = frozenset({
    "installs", "tools", "bin", "lsp", "huaweicloud-plugins",
})

# 历史真实目录必须删除重建 symlink 的只读共享资产。
# #3904：profiles 若被旧兜底规则建成真实空目录，自检的「源非空而目标为空」会判
# 不可用 → 又回退共享 home。保留在 symlink 分支的「真实目录 → continue」豁免之外。
_OVERLAY_FORCE_SYMLINK_DIRS = _OVERLAY_RUNTIME_SYMLINK_DIRS | frozenset({"profiles"})

# issue #3904：overlay 构建「跳过清单」与可用性自检「必需清单」必须同源。
# 历史缺陷：构建把 profiles 跳过（不产出），自检把它列为必需 → 共享 HERMES_HOME
# 一旦有 profiles/（Hermes 多 profile 目录），每条任务必然「构建不产出 → 自检
# 不可用 → 整体回退共享 home」：_SHARED_HOME_LOCK 全局串行、共享 state.db 无界
# 膨胀（生产实测 1.03GB，每任务 skipping resume）、usage_collect 读不到 overlay
# state.db。两表分列于此，自检按「必需 − 跳过」求值，任一侧新增条目都不会再现互斥。
_OVERLAY_NOT_MIRRORED = frozenset({
    "state.db", "state.db-wal", "state.db-shm",
    "config.yaml", ".env", "active_profile",
    "gateway.sock", "gateway.sock.path", "gateway.lock",
    "gateway.pid", "gateway_state.json", "gateway-starts.log",
})

_OVERLAY_REQUIRED_ENTRIES = ("tools", "installs", "skills", "plugins", "auth", "profiles")

def _overlay_entry_kind(entry: str, src_path: str | None = None) -> str:
    if entry.endswith(".lock") or entry in _OVERLAY_LOCK_FILES:
        return "file"
    if entry in _OVERLAY_WRITABLE_DIRS:
        return "dir"
    if entry in _OVERLAY_READONLY_SYMLINK_ENTRIES:
        return "symlink"
    if src_path is not None and os.path.isdir(src_path):
        return "dir"
    return "symlink"

def _is_reparse_point_or_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0)
                        & _stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False

def _remove_path(path: str):
    if os.path.islink(path):
        os.remove(path)
    elif _is_reparse_point_or_link(path):
        os.rmdir(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.exists(path):
        os.remove(path)


def _remove_overlay_tree(path: str):
    try:
        if not os.path.exists(path) and not _is_reparse_point_or_link(path):
            return
        if os.path.islink(path) or _is_reparse_point_or_link(path):
            try:
                os.rmdir(path)
            except OSError:
                try:
                    os.remove(path)
                except OSError as _re:
                    log.debug(f"hermes ACP overlay: could not remove link {path}: {_re}")
            return
        for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
            for _f in files:
                try:
                    os.remove(os.path.join(root, _f))
                except OSError as _fe:
                    log.debug(f"hermes ACP overlay: keep file {root}\\{_f}: {_fe}")
            for _d in dirs:
                _p = os.path.join(root, _d)
                try:
                    if os.path.islink(_p):
                        os.remove(_p)
                    else:
                        os.rmdir(_p)
                except OSError:
                    try:
                        os.rmdir(_p)
                    except OSError:
                        log.debug(f"hermes ACP overlay: kept non-empty dir {_p}")
        try:
            os.rmdir(path)
        except OSError as _de:
            log.debug(f"hermes ACP overlay: overlay dir {path} kept: {_de}")
    except Exception as _e:  # noqa: BLE001 - 清理失败不影响任务
        log.debug(f"hermes ACP overlay: safe removal of {path} failed: {_e}")

def ensure_overlay_writable_dirs(iso_home: str):
    for name in _OVERLAY_WRITABLE_DIRS:
        p = os.path.join(iso_home, name)
        try:
            if _is_reparse_point_or_link(p):
                _remove_path(p)
                log.info(f"hermes ACP overlay: replaced legacy link '{name}' "
                         f"with real dir (issue #439)")
            os.makedirs(p, exist_ok=True)
        except Exception as _e:
            log.warning(f"hermes ACP overlay: ensure real dir '{name}' failed: {_e}")

_PLATFORM_ENABLE_CRED_KEYS = frozenset({
    "FEISHU_APP_ID", "FEISHU_APP_SECRET",
    "DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET",
    "WECOM_BOT_ID", "WECOM_SECRET",
    "WEIXIN_TOKEN", "WEIXIN_ACCOUNT_ID",
    "TELEGRAM_BOT_TOKEN", "SLACK_BOT_TOKEN", "DISCORD_BOT_TOKEN",
    "MATTERMOST_TOKEN", "MATRIX_ACCESS_TOKEN", "MATRIX_PASSWORD",
    "SIGNAL_HTTP_URL", "QQ_APP_ID", "QQ_CLIENT_SECRET",
    "YUANBAO_APP_ID", "YUANBAO_APP_SECRET",
    "BLUEBUBBLES_SERVER_URL", "BLUEBUBBLES_PASSWORD",
    "WHATSAPP_CLOUD_PHONE_NUMBER_ID", "WHATSAPP_CLOUD_ACCESS_TOKEN", "WHATSAPP_ENABLED",
    "TWILIO_ACCOUNT_SID", "GATEWAY_RELAY_URL",
})


def _is_platform_enable_cred(line: str) -> bool:
    key = line.strip()
    if key.startswith("export "):
        key = key[len("export "):].strip()
    key = key.split("=", 1)[0].strip()
    return key in _PLATFORM_ENABLE_CRED_KEYS


def _overlay_supported() -> bool:
    return True


def _junction_dir(target: str, link: str) -> bool:
    if os.name != "nt" or not os.path.isdir(target) or os.path.exists(link):
        return False
    try:
        import subprocess as _sp
        _r = _sp.run(["cmd", "/c", "mklink", "/J", link, target],
                     capture_output=True, text=True, timeout=20,
                     stdin=_sp.DEVNULL, encoding="utf-8", errors="replace")
        return _r.returncode == 0 and os.path.exists(link)
    except Exception:  # noqa: BLE001 - 降级链的下一步会接手
        return False


# 共享 HERMES_HOME 模式下的进程级串行锁：state.db 是单文件，并发 hermes 任务
# 会抢 SQLite 写锁。worker 本来串行跑任务，这把锁只在回退共享 home 时生效。
_SHARED_HOME_LOCK = __import__("threading").Lock()

# issue #3904：overlay 回退计数（正常应为 0；>0 说明构建/自检仍有缺口）。
# 不落 runtime_credentials 指标列：已盖章迁移 202611240006 再补列在存量库不生效
# （只对新库生效），心跳 UPDATE 会以 Unknown column 整条失败，风险大于收益。
# 这里维护进程内累计 + 单行结构化日志（Loki `|= "ACP_OVERLAY_FALLBACK"` 可直接计数）。
_OVERLAY_FALLBACK_TOTAL = 0
_OVERLAY_FALLBACK_LOCK = __import__("threading").Lock()

# 回退共享 home 的 cwd 集合：usage_collect 据此决定账本要不要读共享 state.db。
# 不能无条件回退读共享账本（overlay 缺失也可能只是「本任务没跑过 hermes」，
# 无条件读会把共享库里别的历史累计整段当成本次用量），所以由真正发生回退的
# `stream_execute` 打标，用量采集侧只认标记过的 cwd。
# worker 进程长驻、cwd 会一直累积 → 上限 512 条，超出按插入顺序淘汰最早的。
_SHARED_HOME_FALLBACK_CWDS: dict[str, None] = {}
_FALLBACK_CWD_MAX = 512


def _mark_shared_home_fallback(cwd: str) -> None:
    with _OVERLAY_FALLBACK_LOCK:
        _SHARED_HOME_FALLBACK_CWDS[cwd or "."] = None
        while len(_SHARED_HOME_FALLBACK_CWDS) > _FALLBACK_CWD_MAX:
            _SHARED_HOME_FALLBACK_CWDS.pop(next(iter(_SHARED_HOME_FALLBACK_CWDS)))


def shared_home_fallback_cwds() -> set[str]:
    with _OVERLAY_FALLBACK_LOCK:
        return set(_SHARED_HOME_FALLBACK_CWDS)


def _record_overlay_fallback() -> int:
    global _OVERLAY_FALLBACK_TOTAL
    with _OVERLAY_FALLBACK_LOCK:
        _OVERLAY_FALLBACK_TOTAL += 1
        return _OVERLAY_FALLBACK_TOTAL


def overlay_fallback_total() -> int:
    with _OVERLAY_FALLBACK_LOCK:
        return _OVERLAY_FALLBACK_TOTAL


def _overlay_fallback_tier(notes: list[str]) -> str:
    joined = " ".join(notes or [])
    for tier in ("build_failed", "build_error", "mirror", "junction"):
        if tier in joined:
            return tier
    return "-"


def _overlay_unusable_reasons(iso_home: str, src_home: str) -> list[str]:
    reasons: list[str] = []
    for entry in _OVERLAY_REQUIRED_ENTRIES:
        if entry in _OVERLAY_NOT_MIRRORED:
            continue
        _src = os.path.join(src_home, entry)
        if not os.path.exists(_src):
            continue
        _dst = os.path.join(iso_home, entry)
        if not os.path.exists(_dst):
            reasons.append(f"{entry}:missing")
            continue
        try:
            if os.path.isdir(_dst) and not os.listdir(_dst) and os.listdir(_src):
                reasons.append(
                    f"{entry}:empty(src={len(os.listdir(_src))})")
        except Exception:  # noqa: BLE001 - 列目录失败按不可用处理
            reasons.append(f"{entry}:listdir_failed")
    return reasons


def _overlay_looks_usable(iso_home: str, src_home: str) -> bool:
    return not _overlay_unusable_reasons(iso_home, src_home)


def _build_overlay_home(iso_home: str, src_home: str) -> list[str]:
    _notes: list[str] = []
    try:
        if os.path.isdir(src_home):
            for entry in os.listdir(src_home):
                dst = os.path.join(iso_home, entry)
                # 跳过覆写的条目 / 网关控制文件（清单见 _OVERLAY_NOT_MIRRORED，与自检同源）
                if entry in _OVERLAY_NOT_MIRRORED:
                    continue
                src = os.path.join(src_home, entry)
                kind = _overlay_entry_kind(entry, src)
                try:
                    if kind == "dir":
                        if _is_reparse_point_or_link(dst) or \
                                (os.path.exists(dst) and not os.path.isdir(dst)):
                            _remove_path(dst)
                        os.makedirs(dst, exist_ok=True)
                    elif kind == "file":
                        if _is_reparse_point_or_link(dst) or \
                                (os.path.exists(dst) and not os.path.isfile(dst)):
                            _remove_path(dst)
                        if not os.path.exists(dst):
                            with open(dst, "a", encoding="utf-8"):
                                pass
                    else:
                        if os.path.isdir(dst) and not os.path.islink(dst):
                            # 2026-10-28 修复（initialize 100s 超时善后）：installs/tools 等新归入
                            # symlink 的自管运行时，历史上被 #439 兜底规则建成"真实空目录"
                            # （或 hermes 懒安装留下的半成品 tools/python-*.staging-*）。
                            # 空目录/下载残骸对引擎不可用（bootstrap 判"未装完"→联网重下），
                            # 必须删除换成指向源 home 的 symlink；只有 issue #416 降级复制的
                            # 完整资产（非运行时目录）才 continue 保留。
                            if entry in _OVERLAY_FORCE_SYMLINK_DIRS:
                                _remove_path(dst)
                            else:
                                continue
                        if os.path.isfile(dst) and not os.path.islink(dst):
                            if entry in _OVERLAY_FORCE_SYMLINK_DIRS:
                                _remove_path(dst)
                            else:
                                continue
                        if _is_reparse_point_or_link(dst):
                            # 遗留/失效链接 → 删除重建
                            _remove_path(dst)
                        try:
                            os.symlink(src, dst)
                        except Exception as _sl_e:
                            if os.path.isdir(src) and _junction_dir(src, dst):
                                log.info(f"hermes ACP overlay: dir '{entry}' linked via "
                                         f"junction (symlink failed: {_sl_e})")
                                _notes.append(f"{entry}:tier=junction")
                                continue
                            # issue #416（E7/T5）：Windows 非管理员/未开 Developer Mode 时
                            # os.symlink 抛 OSError（缺 SeCreateSymbolicLinkPrivilege），
                            # 旧逻辑 except:pass 静默吞掉 → overlay home 缺 skills/plugins/auth
                            # → hermes ACP 启动后加载资产失败即死（exit rc!=0、无诊断）。
                            # 降级为复制（文件 copy2；目录递归有界复制），并留 WARNING 供 worker
                            # 日志定位（随 13 台 worker 升级合入后可收敛根因）。
                            _notes.append(f"{entry}:tier=mirror(symlink={_sl_e})")
                            _mirror_without_symlink(src, dst, entry, str(_sl_e))
                except Exception as _e_e:
                    log.warning(f"hermes ACP overlay: build entry '{entry}' failed: {_e_e}")
                    _notes.append(f"{entry}:build_failed({_e_e})")

        ensure_overlay_writable_dirs(iso_home)

        # gateway-ctl-cleanup（2026-10-24 修复）：清掉历史遗留的网关控制文件链接——
        # 修复部署前建成的隔离 home 里已经镜像了 gateway.lock 等符号链接，不清理的话
        # 这些老 home 上的任务在 hermes 升级（带 lstat 加固）后仍会失败。
        for _gw_entry in ("gateway.sock", "gateway.sock.path", "gateway.lock",
                          "gateway.pid", "gateway_state.json", "gateway-starts.log"):
            _gw_dst = os.path.join(iso_home, _gw_entry)
            try:
                if os.path.islink(_gw_dst):
                    os.unlink(_gw_dst)
            except Exception:
                pass

        src_cfg = os.path.join(src_home, "config.yaml")
        dst_cfg = os.path.join(iso_home, "config.yaml")
        if os.path.isfile(src_cfg):
            try:
                import re
                with open(src_cfg, "r", encoding="utf-8") as f:
                    cfg_text = f.read()
                cfg_text = re.sub(r'(tool_progress:\s*)\w+', r'\g<1>new', cfg_text)
                with open(dst_cfg, "w", encoding="utf-8") as f:
                    f.write(cfg_text)
            except Exception:
                shutil.copy2(src_cfg, dst_cfg)

        # 覆写 .env：保留源凭据 + pin HERMES_HOME
        src_env = os.path.join(src_home, ".env")
        dst_envf = os.path.join(iso_home, ".env")
        env_body = ""
        if os.path.isfile(src_env):
            try:
                with open(src_env, "r", encoding="utf-8") as f:
                    for line in f:
                        stripped = line.strip()
                        if stripped.startswith("HERMES_HOME=") or stripped.startswith("export HERMES_HOME="):
                            continue
                        if _is_platform_enable_cred(stripped):
                            # 平台适配器启用凭据不带给子 home（2026-11-18 修复）：
                            # hermes 网关「env 里有平台凭据 ⇒ 自动启用该平台」，于是每个
                            # ACP 子 home 的网关都去抢同一个飞书 app_id；宿主网关已占用 →
                            # 子网关 non-retryable 启动冲突 → 直接退出 → prompt 无人处理，
                            # IM 侧表现为「发消息完全没有回复」（task status=error text_len=0）。
                            # chat/task 任务不需要任何 IM 适配器（收发是 grape 自己的引擎）。
                            continue
                        env_body += line
            except Exception:
                pass
        if env_body and not env_body.endswith("\n"):
            env_body += "\n"
        env_body += f"HERMES_HOME='{iso_home}'\n"
        try:
            with open(dst_envf, "w", encoding="utf-8") as f:
                f.write(env_body)
            os.chmod(dst_envf, 0o600)
        except Exception:
            pass

    except Exception as e:
        log.warning(f"hermes ACP overlay build error: {e}")
        _notes.append(f"build_error({e})")
    return _notes

# ── issue #416（E7/T5）：Windows overlay home 无符号链接权限时的降级镜像 ──
# 单文件复制上限：防止把超大缓存（模型/向量库）整体拷进 overlay 拖死启动。
_MIRROR_FILE_MAX_BYTES = 10 * 1024 * 1024

class _MirrorBudgetExceeded(Exception):

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


# 递归复制上限：只读共享资产通常在几十 MB 以内；触上限说明这不是可复制资产
# （模型缓存、node_modules 之类），改为回退共享 home 比复制半成品安全。
_MIRROR_MAX_FILES = 5000
_MIRROR_MAX_BYTES = 512 * 1024 * 1024


def _mirror_without_symlink(src: str, dst: str, entry: str, reason: str):
    _budget = {"files": _MIRROR_MAX_FILES, "bytes": _MIRROR_MAX_BYTES}
    _skipped: list[str] = []

    def _copy_tree(_src: str, _dst: str, _rel: str = "") -> None:
        os.makedirs(_dst, exist_ok=True)
        for sub in os.listdir(_src):
            _s = os.path.join(_src, sub)
            _d = os.path.join(_dst, sub)
            _name = f"{_rel}/{sub}" if _rel else sub
            try:
                if os.path.islink(_s) or _is_reparse_point_or_link(_s):
                    _real = os.path.realpath(_s)
                    if os.path.isdir(_real):
                        _copy_tree(_real, _d, _name)
                    elif os.path.isfile(_real):
                        _budget["files"] -= 1
                        _budget["bytes"] -= os.path.getsize(_real)
                        if _budget["files"] < 0 or _budget["bytes"] < 0:
                            raise _MirrorBudgetExceeded(_name)
                        shutil.copy2(_real, _d)
                    else:
                        _skipped.append(_name)
                elif os.path.isdir(_s):
                    _copy_tree(_s, _d, _name)
                elif os.path.isfile(_s):
                    _size = os.path.getsize(_s)
                    if _size > _MIRROR_FILE_MAX_BYTES:
                        _skipped.append(f"{_name}({_size}B)")
                        continue
                    _budget["files"] -= 1
                    _budget["bytes"] -= _size
                    if _budget["files"] < 0 or _budget["bytes"] < 0:
                        raise _MirrorBudgetExceeded(_name)
                    shutil.copy2(_s, _d)
                else:
                    _skipped.append(_name)
            except _MirrorBudgetExceeded:
                raise
            except Exception:  # noqa: BLE001 - 单条失败不放弃整棵树
                _skipped.append(_name)

    try:
        if os.path.isfile(src):
            if os.path.getsize(src) > _MIRROR_FILE_MAX_BYTES:
                log.warning(f"hermes ACP overlay: skip large file '{entry}' "
                            f"({os.path.getsize(src)} bytes > cap, symlink failed: {reason})")
                return
            shutil.copy2(src, dst)
        elif os.path.isdir(src):
            _copy_tree(src, dst)
        else:
            log.warning(f"hermes ACP overlay: skip special entry '{entry}' "
                        f"(symlink failed: {reason})")
        if _skipped:
            log.warning(f"hermes ACP overlay: dir '{entry}' mirrored with "
                        f"{len(_skipped)} skipped item(s) (e.g. {_skipped[:3]}; "
                        f"symlink failed: {reason})")
    except _MirrorBudgetExceeded as _b:
        # 超预算 = 这个 entry 复制不完，删掉半成品让自检回退共享 home
        log.warning(f"hermes ACP overlay: mirror of '{entry}' exceeded budget at "
                    f"'{_b.name}' (files={_MIRROR_MAX_FILES}, bytes={_MIRROR_MAX_BYTES}); "
                    f"removing partial copy, overlay will fall back to shared home")
        try:
            _remove_path(dst)
        except Exception as _pe:
            log.debug(f"hermes ACP overlay: partial mirror removal failed: {_pe}")
    except Exception as _cp_e:
        log.warning(f"hermes ACP overlay: mirror fallback for '{entry}' failed: {_cp_e}")


from src.domains.runtime.agents.sandbox.backends.api import (  # noqa: F401
    TransportError, TransportTimeout, TransportClosed, ACPTransport,
)
from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxTransport  # noqa: F401
from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxTransport  # noqa: F401


# [P0-1/A5] PipeTransport 已迁 acp_client.py，经顶部 import re-export（引用点零改动）
def _run_acp_session(
    transport: ACPTransport,
    prompt: str,
    cwd: str,
    session_id: str,
    label: str,
    max_exec_seconds: int,
    session_mode: str = "new",
    silent_timeout: float = 60.0,
    text_idle_timeout: float = 300.0,
    tool_idle_timeout: float = 300.0,
    on_message: Callable | None = None,
) -> Generator[tuple[str, object], None, None]:
    collected_text: list[str] = []
    new_session_id = session_id
    error_events: list[str] = []

    event_queue: list[tuple[str, object]] = []
    queue_lock = threading.Lock()
    prompt_done = threading.Event()
    prompt_result: dict = {}

    # 文本缓冲区 + messageId 分桶
    _text_buf: list[str] = []
    _think_buf: list[str] = []
    _text_mid: str | None = None
    _think_mid: str | None = None
    _BUF_MAX = 200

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

    def _on_message_internal(msg_type: str, content, message_id: str | None = None):
        nonlocal _text_mid, _think_mid
        if msg_type == "text":
            if message_id is not None and message_id != _text_mid:
                _flush_text()
                _text_mid = message_id
            _text_buf.append(content)
            if sum(len(s) for s in _text_buf) >= _BUF_MAX:
                _flush_text()
        elif msg_type == "thinking":
            if message_id is not None and message_id != _think_mid:
                _flush_thinking()
                _think_mid = message_id
            _think_buf.append(content)
            if sum(len(s) for s in _think_buf) >= _BUF_MAX:
                _flush_thinking()
        elif msg_type == "tool_use":
            _flush_text()
            _flush_thinking()
            _enqueue("tool_use", content)
        elif msg_type == "tool_finish":
            _flush_text()
            _flush_thinking()
            _enqueue("tool_finish", content)
        elif msg_type == "tool_result":
            _enqueue("tool_result", content)
        if on_message:
            try:
                on_message(msg_type, content, prompt_done)
            except Exception:
                log.exception(f"{label}on_message callback raised; ignored")

    def _enqueue(et, data):
        with queue_lock:
            event_queue.append((et, data))

    client = _HermesACPSimpleClient(
        transport=transport,
        label=label,
        on_message=_on_message_internal,
        on_prompt_done=lambda result: (
            prompt_result.update(result),
            prompt_done.set(),
        ),
        on_prompt_error=lambda err: (
            error_events.append(err),
            prompt_done.set(),
        ),
    )

    _GLOBAL_TIMEOUT = max_exec_seconds * 2
    _global_deadline = time.monotonic() + _GLOBAL_TIMEOUT
    client.start_reader(
        silent_timeout=silent_timeout,
        global_deadline=_global_deadline,
    )

    try:
        init_result, init_err = client.request("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
            "clientCapabilities": {},
        }, timeout=100)
        if init_err:
            error_events.append(f"initialize failed: {init_err}")
            yield ("done", _done_result(-1, "", session_id, error_events, ""))
            return

        log.info(f"{label}hermes ACP initialized")

        yield ("step_start", "Step 1 started (session: ACP)")
        cwd_arg = cwd if cwd else "."
        if session_mode == "resume" and session_id:
            result, err = client.request("session/resume", {
                "cwd": cwd_arg, "sessionId": session_id, "mcpServers": [],
            }, timeout=100)
            if err:
                log.warning(f"{label}hermes ACP resume {session_id[:12]}... failed: {err}, creating new")
                result, err = client.request("session/new", {
                    "cwd": cwd_arg, "mcpServers": [],
                }, timeout=100)
            else:
                _check_sid = _extract_session_id(result)
                if not _check_sid:
                    log.warning(f"{label}hermes ACP resume returned no session ID "
                                f"(session missing/expired), creating new")
                    result, err = client.request("session/new", {
                        "cwd": cwd_arg, "mcpServers": [],
                    }, timeout=100)
        else:
            result, err = client.request("session/new", {
                "cwd": cwd_arg, "mcpServers": [],
            }, timeout=100)
        if err:
            error_events.append(_format_session_error("session/new", err))
            yield ("done", _done_result(-1, "", session_id, error_events, ""))
            return
        new_session_id = _extract_session_id(result) or session_id
        log.info(f"{label}hermes ACP session: {new_session_id[:12]}...")

        client.clear_pending()

        _prompt_id = client.next_id()
        _prompt_evt = client.register_pending(_prompt_id)
        client.set_prompt_req_id(_prompt_id)

        def _send_prompt(_pid=_prompt_id, _sp=prompt):
            msg = {"jsonrpc": "2.0", "id": _pid, "method": "session/prompt",
                   "params": {"sessionId": new_session_id,
                              "prompt": [{"type": "text", "text": _sp}]}}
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
        _last_event_type = ""
        # [看门狗 2026-11-12] stderr 指纹双信号: hermes 每步都打 stderr
        # (tool completed / OpenAI client created / API call ...), 事件流静默但 stderr
        # 尾部仍在变化 = 进程活跃, 不应判死. 每 10s 采样一次 _tail_stderr 尾指纹,
        # 变化即刷新 _stderr_fp_ts. 判死条件收紧为「事件流 AND stderr 双静默」.
        # bwrap/PipeTransport 无 _tail_stderr → 指纹恒定 → 行为与修复前一致(不回归).
        _stderr_fp = None
        _stderr_fp_ts = time.time()
        _fp_poll_ts = 0.0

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

            if prompt_done.is_set():
                break

            # hermes 进程退出但没发 PromptResponse → 兼容性兜底
            if client.is_reader_done() and not prompt_done.is_set():
                if collected_text:
                    # P2-4 修复：hermes 崩溃前输出部分文本不应判为成功
                    log.warning(f"{label}hermes ACP reader EOF with {len(collected_text)} text chunks, hermes exited unexpectedly")
                    prompt_result["stopReason"] = "error"
                    error_events.append("hermes exited unexpectedly with partial output (reader EOF before PromptResponse)")
                    break
                error_events.append("hermes process exited before prompt completed")
                # P2-8 说明：通过 hasattr 检查 transport 是否有诊断方法。
                # DevBoxTransport / CubeSandboxTransport 有 _tail_stderr + sandbox 属性，
                # PipeTransport（bwrap）没有——bwrap 路径丢失诊断信息但不影响功能。
                try:
                    if hasattr(transport, '_tail_stderr'):
                        _stderr_tail = transport._tail_stderr()
                        if _stderr_tail:
                            error_events.append(f"stderr: {_stderr_tail[:500]}")
                            log.warning(f"{label}hermes process exited, stderr: {_stderr_tail[:500]}")
                    else:
                        log.debug(f"{label}transport has no _tail_stderr (bwrap path), no stderr diagnostics")
                except Exception:
                    pass
                break

            # [看门狗 2026-11-12] stderr 指纹采样(每 10s 一次, 采样的是尾 300 字节)
            _now_fp = time.time()
            if _now_fp - _fp_poll_ts >= 10:
                _fp_poll_ts = _now_fp
                _fn_fp = getattr(transport, "_tail_stderr", None)
                if _fn_fp:
                    try:
                        _fp_cur = (_fn_fp(300) or "")[-150:]
                        if _fp_cur != _stderr_fp:
                            _stderr_fp = _fp_cur
                            _stderr_fp_ts = _now_fp
                    except Exception:
                        pass
            # 分级超时：text 后 text_idle_timeout → 视为完成；
            #   tool 后 tool_idle_timeout → 超时终止(事件流 AND stderr 双静默才杀)
            elapsed_silent = time.time() - _last_activity
            if _last_event_type == "text" and elapsed_silent > text_idle_timeout:
                log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, assuming done (response lost)")
                prompt_result["stopReason"] = "end_turn"
                break
            if elapsed_silent > tool_idle_timeout and (time.time() - _stderr_fp_ts) > tool_idle_timeout:
                if elapsed_silent > tool_idle_timeout:
                    log.info(f"{label}hermes ACP events silent {elapsed_silent:.0f}s but stderr "
                             f"active {time.time() - _stderr_fp_ts:.0f}s ago, agent alive, keep waiting")
                # 诊断：超时时 dump err.log + out.jsonl 尾部，定位 hermes 卡在哪
                _stderr_tail = ""
                _stdout_tail = ""
                _tail_fn = getattr(transport, '_tail_stderr', None)
                if _tail_fn:
                    try:
                        _stderr_tail = _tail_fn(3000) or ""
                    except Exception as _e:
                        _stderr_tail = f"(read stderr failed: {_e})"
                _read_fn = getattr(transport, 'sandbox', None)
                if _read_fn:
                    try:
                        _out_path = getattr(transport, 'out_path', '')
                        if _out_path and hasattr(_read_fn, 'read_file_bytes'):
                            _data = _read_fn.read_file_bytes(_out_path)
                            _text = _data.decode("utf-8", errors="replace") if isinstance(_data, bytes) else str(_data)
                            _stdout_tail = _text[-3000:]
                    except Exception as _e:
                        _stdout_tail = f"(read stdout failed: {_e})"
                _diag = f"hermes ACP silent {elapsed_silent:.0f}s, timeout\n--- stderr (last 3000) ---\n{_stderr_tail}\n--- stdout (last 3000) ---\n{_stdout_tail}"
                log.warning(f"{label}{_diag[:500]}")
                yield ("text", f"[diagnostic] {_diag}")
                yield ("error", f"silent timeout {elapsed_silent:.0f}s; stderr: {_stderr_tail[:300]}")
                prompt_result["stopReason"] = "timeout"
                prompt_result["errors"] = [f"silent timeout {elapsed_silent:.0f}s; stderr: {_stderr_tail[:300]}"]
                break

            # 全局超时
            if time.time() - _global_start > _GLOBAL_TIMEOUT:
                log.warning(f"{label}hermes ACP global timeout ({_GLOBAL_TIMEOUT}s) exceeded")
                prompt_result["stopReason"] = "timeout"
                break

            time.sleep(0.05)

        _flush_text()
        _flush_thinking()

        stop_reason = prompt_result.get("stopReason", "")
        log.info(f"{label}hermes ACP done: stopReason={stop_reason}")

        # Issue #6128：与类方法 stream_execute 同口径——消费 pending，stopReason=error
        # 时把引擎错误载荷写入 error_events（云沙箱路径此前同样只置 -1 无详情）。
        _pending_prompt_errors = _consume_pending_prompt_errors(client, label)
        if stop_reason == "error":
            for _pe in _prompt_error_events(prompt_result, _pending_prompt_errors):
                if _pe not in error_events:
                    error_events.append(_pe)
        elif _pending_prompt_errors:
            log.warning(f"{label}hermes ACP prompt errors arrived without error stop: "
                        f"{_pending_prompt_errors[:2]}")

        # issue #727 / PR !2367 E2E：PromptResponse result.usage 直报——云沙箱路径
        # （_run_acp_session）此前漏移植此段（只加在了类方法 stream_execute），且云侧
        # state.db 设计上不导出（WAL）→ 直报是唯一通道 → 0 落账。与类方法版同口径：
        # snake/camel 别名在 _extract_prompt_usage 内统一（camel 为 2026-11-27 补）。
        _usage_rec = _extract_prompt_usage(prompt_result.get("result"))
        if _usage_rec is not None:
            log.info(f"{label}hermes ACP prompt usage: {json.dumps(_usage_rec, ensure_ascii=False)}")
            yield ("usage", _usage_rec)

        yield ("step_finish", f"Step 1 done (stopReason={stop_reason})")

        # 消费残留事件
        with queue_lock:
            if event_queue:
                for et, data in event_queue[:]:
                    yield (et, data)
                event_queue.clear()

        if stop_reason == "end_turn" and not error_events:
            exit_code = 0
        elif stop_reason == "timeout":
            exit_code = -1
        elif stop_reason == "error":
            exit_code = -1
        elif error_events:
            exit_code = -1
        else:
            exit_code = 0

        full_text = "\n".join(collected_text)

        yield ("done", {
            "exit_code": exit_code,
            "text": full_text,
            "oc_session_id": new_session_id,
            "errors": error_events,
            "self_reported_error": stop_reason == "error",
        })

    except Exception as e:
        log.error(f"{label}hermes ACP exception: {e}", exc_info=True)
        error_events.append(str(e))
        yield ("done", {
            "exit_code": -1, "text": "\n".join(collected_text),
            "oc_session_id": new_session_id,
            "errors": error_events,
        })
    finally:
        client.close()

