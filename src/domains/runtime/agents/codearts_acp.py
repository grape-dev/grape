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

_ACP_REQUEST_TIMEOUT = 30.0
_PROC_KILL_WAIT = 5.0
_EVENT_PUMP_INTERVAL = 0.05
_CRASH_TAIL_GRACE = 0.1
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
        return ["acp"]

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env.setdefault("CODEARTS_CLI_AK", "dummy")
        env.setdefault("CODEARTS_CLI_SK", "dummy")
        keys = _custom_provider_keys()
        if keys:
            env["CUSTOM_PROVIDER_KEYS"] = keys
        env.setdefault("PLUGIN_ENV", "hc")
        env.setdefault("OPENCODE_MODE", "tui")
        env.setdefault("OPENCODE_CONFIG", _MODEL_CONFIG_PATH)
        env.setdefault("KERNEL_CONFIG_DIR",
                       os.path.dirname(_MODEL_CONFIG_PATH))
        if "KERNEL_DATA_DIR" not in env:
            _default_db = os.path.expanduser(
                "~/.local/share/opencode/opencode.db")
            _pkg_cli_data = os.path.expanduser(
                "~/runtime/codearts/cli-data")
            if os.path.exists(_default_db) and os.path.isdir(_pkg_cli_data):
                env["KERNEL_DATA_DIR"] = _pkg_cli_data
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
            done_errors: list[str] = []
            if stop_reason == "error":
                _pr = prompt_result.get("result") or {}
                if isinstance(_pr, dict) and isinstance(_pr.get("error"), dict):
                    _em = _pr["error"].get("message", str(_pr["error"]))[:300]
                    done_errors.append(f"prompt error: {_em}")
                else:
                    done_errors.append("prompt error: engine returned stopReason=error without details")
            full_text = "".join(collected_text)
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
