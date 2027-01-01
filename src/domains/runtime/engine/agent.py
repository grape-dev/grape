
"""Runtime Agent 主流程。

数值来源（Issue #4921 B2 台账）：
- _SWEEP_BG_INTERVAL 默认 2s：来源=五源登记：<undecided: 缺孤儿 sweep 合并批频率与 /proc 扫描耗时实测>；待决策占位，非最终策略值；env GRAPE_SWEEP_BG_INTERVAL_SEC 可覆盖。
- _CREDENTIAL_RETRY_SCHEDULE_DEFAULT 退避表 60/300/900/1800s：来源=Issue #8051 需求举例（1/5/15/30 分钟）；env RUNTIME_CREDENTIAL_RETRY_SCHEDULE 可覆盖。
- RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS：未配置/非法=不重试（单次尝试，fail-closed）；来源=五源登记：<undecided: 缺网关 403 持续时长分布与恢复容忍度业务要求>；待决策占位，非最终策略值；env 配置正整数时生效，登记见 docs/issue-8051/pending-values.md。
- RUNTIME_CREDENTIAL_RESET_POLL_SECONDS：未配置/非法=单次 whoami 检查后不轮询（仍被阻断则退出，fail-closed）；来源=五源登记：<undecided: 缺管理端重置到 worker 恢复的时延容忍度测量/要求>；待决策占位，非最终策略值；env 配置正数时轮询，登记见 docs/issue-8051/pending-values.md。
"""

from src.kernel.user_ids import has_user_id
import sys

if sys.version_info < (3, 10):
    print(f"RuntimeAgent requires Python >= 3.10 (got {sys.version.split()[0]}). "
          f"请用 python3.12 重建 venv: python3.12 -m venv .venv && .venv/bin/pip install aiohttp bcrypt click httpx",
          file=sys.stderr)
    sys.exit(1)

import asyncio, json, os, random, re, time
import threading as _threading_sweep
import contextlib
import functools
import base64 as _b64
import urllib.request as _urllib
import shutil as _shutil

from src.domains.runtime.engine.isolated_pidns import (
    EXIT_PREFLIGHT_FAILED as _EXIT_PREFLIGHT_FAILED,
)

_CODEARTS_ALLOW_PERMS = [
    {"permission": "browser", "pattern": "*", "action": "ask"},
    {"permission": "edit", "pattern": "*", "action": "allow"},
    {"permission": "write", "pattern": "*", "action": "allow"},
    {"permission": "webfetch", "pattern": "*", "action": "ask"},
    {"permission": "websearch", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_write", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_read", "pattern": "*", "action": "allow"},
    {"permission": "dotfile", "pattern": "*", "action": "ask"},
]

from src.kernel.config import log, CHAT_CWD_BASE, log_context, env_int
from src.kernel.security_audit import strip_keyring_local_admin_env
from src.domains.runtime.engine.client import (
    CredentialRevokedError,
    is_credential_rejection_text,
)
from src.domains.runtime.engine.metrics_collect import (
    _unix_metrics_psutil_fill, _windows_metrics_fallback, disk_capacity_snapshot,
)
from src.domains.runtime.engine.runtime_id_guard import RuntimeIdMissingError, RUNTIME_ID_MISSING
from src.domains.runtime.engine.acp_bootstrap import (
    SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS,
    SESSION_TOKEN_PREFLIGHT_RETRIES,
    _is_spawn_failure,
    preflight_acp_session_token,
    session_token_preflight_required,
)
# Issue #6187：探活缺省间隔的唯一来源（worker 周期探测 / server 新鲜窗口 / insight
# 探活循环共用）——两侧缺省漂移会让「新鲜窗口(2×间隔) 短于间隔」重现 #700 healthy 抖动。
from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds
from src.domains.runtime.engine.skill_materialize import (
    resolve_skill_recovery_dst,
    skill_recovery_hint_text,
)
from src.domains.runtime.engine import obs_counter as _obs_counter_mod
from src.domains.runtime.engine.repogit import (
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    _build_qa_delivery_env,
    record_qa_delivery_env_build_failed,
)
from src.domains.mgmt import public as _mgmt_token
from src.domains.runtime.engine.result_flags import (
    result_failure_reason as _result_failure_reason,
    result_is_error as _result_is_error,
)

_WORKER_CAPACITY_QUEUE_REASON = "worker_capacity_queue"
_SESSION_BUSY_QUEUE_REASON = "session_busy_queue"


def _get_task_token(task: dict) -> str:
    return _mgmt_token.task_token(task)

_credential_revoked = asyncio.Event()

RUNTIME_CREDENTIAL_INVALID = "RUNTIME_CREDENTIAL_INVALID"
CREDENTIAL_STATE_FILENAME = "worker-credential-state.json"
CREDENTIAL_STATE_VERSION = 2

_CREDENTIAL_RETRY_SCHEDULE_DEFAULT = (60.0, 300.0, 900.0, 1800.0)


def _credential_retry_limit() -> int:
    # B2 pending value: unset/invalid env disables retries (single attempt)
    # instead of imposing an unmeasured cap. See docs/issue-8051/pending-values.md.
    return env_int(
        "RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS",
        0,
        minimum=0, maximum=20,
        why="worker credential gateway 403 retry attempt cap (unset=no retry, pending measurement)")


def _credential_retry_schedule() -> tuple:
    raw = (os.environ.get("RUNTIME_CREDENTIAL_RETRY_SCHEDULE") or "").strip()
    if not raw:
        return _CREDENTIAL_RETRY_SCHEDULE_DEFAULT
    vals = []
    for part in raw.split(","):
        part = part.strip()
        try:
            val = float(part)
        except (TypeError, ValueError):
            log.warning(f"RUNTIME_CREDENTIAL_RETRY_SCHEDULE={raw!r} not numeric, "
                        f"using default {list(_CREDENTIAL_RETRY_SCHEDULE_DEFAULT)}")
            return _CREDENTIAL_RETRY_SCHEDULE_DEFAULT
        if val <= 0:
            log.warning(f"RUNTIME_CREDENTIAL_RETRY_SCHEDULE={raw!r} contains "
                        f"non-positive value, using default "
                        f"{list(_CREDENTIAL_RETRY_SCHEDULE_DEFAULT)}")
            return _CREDENTIAL_RETRY_SCHEDULE_DEFAULT
        vals.append(val)
    return tuple(vals) if vals else _CREDENTIAL_RETRY_SCHEDULE_DEFAULT


def _credential_retry_delay(attempt: int) -> float:
    sched = _credential_retry_schedule()
    idx = min(max(int(attempt), 0), len(sched) - 1)
    return float(sched[idx])


def _credential_reset_poll_interval() -> float | None:
    # B2 pending value: unset/invalid env disables unbounded polling; callers
    # fail closed after one whoami check. See docs/issue-8051/pending-values.md.
    raw = (os.environ.get("RUNTIME_CREDENTIAL_RESET_POLL_SECONDS") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        log.warning(f"RUNTIME_CREDENTIAL_RESET_POLL_SECONDS={raw!r} not numeric; "
                    "polling disabled (pending measurement)")
        return None
    if val <= 0:
        log.warning(f"RUNTIME_CREDENTIAL_RESET_POLL_SECONDS={raw!r} non-positive; "
                    "polling disabled (pending measurement)")
        return None
    return val


def _credential_state_is_legacy(state: dict) -> bool:
    try:
        return int((state or {}).get("state_version") or 1) < CREDENTIAL_STATE_VERSION
    except (TypeError, ValueError):
        return True


def _parse_credential_time(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1]
    try:
        dt = _datetime.datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_datetime.timezone.utc)
    return dt


def _credential_reset_supersedes(whoami: dict) -> bool:
    reset_at = (whoami or {}).get("credential_state_reset_at")
    reset_dt = _parse_credential_time(reset_at)
    if reset_dt is None:
        return False
    rejected_at = (whoami or {}).get("credential_rejected_at")
    rejected_dt = _parse_credential_time(rejected_at)
    if rejected_dt is None:
        return True
    return reset_dt >= rejected_dt


def _register_http_status(client) -> tuple[int, str]:
    err = getattr(client, "last_http_error", None) or {}
    try:
        status = int(err.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return status, str(err.get("text") or "")


def _register_rejection_kind(status: int, text: str) -> str:
    if status == 401:
        return "credential_rejected"
    if status == 403:
        return ("credential_rejected"
                if is_credential_rejection_text(text) else "gateway_403")
    return "ok"


def _credential_gateway_retry_pending(client, now: float) -> bool:
    due = getattr(client, "_credential_gateway_403_next_at", None)
    if due is None:
        return False
    try:
        return float(now) < float(due)
    except (TypeError, ValueError):
        return False


def _note_gateway_403(client, *, now: float, reregister_interval: float,
                      error_text: str = "") -> tuple:
    attempts = int(getattr(client, "_credential_gateway_403_attempts", 0) or 0) + 1
    client._credential_gateway_403_attempts = attempts
    limit = _credential_retry_limit()
    if attempts <= limit:
        delay = _credential_retry_delay(attempts - 1)
        client._credential_gateway_403_next_at = float(now) + delay
        log.warning(
            f"register blocked by gateway HTTP 403 (no terminal credential marker; "
            f"attempt {attempts}/{limit}), retrying in {delay:.0f}s: "
            f"{str(error_text or '')[:120]}")
        return attempts, delay
    delay = float(reregister_interval)
    client._credential_gateway_403_next_at = float(now) + delay
    log.warning(
        f"register blocked by gateway HTTP 403; retry limit {limit} reached, "
        f"falling back to periodic re-register in {delay:.0f}s: "
        f"{str(error_text or '')[:120]}")
    return attempts, delay


def _reset_gateway_403_retry(client) -> None:
    client._credential_gateway_403_attempts = 0
    client._credential_gateway_403_next_at = None


def _own_install_dir() -> str:
    from src.domains.runtime.engine.os_adapter import install_dir
    return install_dir()


def _credential_state_path():
    import pathlib
    from src.domains.runtime.engine.contract_guard import cache_dir
    _install = _own_install_dir()
    if _install and os.path.isfile(os.path.join(_install, "VERSION")):
        _data = os.path.join(_install, "data")
        _writable = (os.access(_data, os.W_OK) if os.path.isdir(_data)
                     else os.access(_install, os.W_OK))
        if _writable:
            return pathlib.Path(_data) / CREDENTIAL_STATE_FILENAME
    return cache_dir() / CREDENTIAL_STATE_FILENAME


def _note_credential_invalid(client, device_name, installed, *, reason: str) -> bool:
    token = str(getattr(client, "token", "") or "")
    if _credential_terminal_state_for(token):
        return False
    try:
        import hashlib as _hashlib
        _h = _hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
    except Exception:
        return False
    _engines = [str((e or {}).get("name") or "") for e in (installed or [])
                if (e or {}).get("name")]
    _now = _datetime.datetime.now(_datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    _state = {"token_hash": _h, "prefix": token[:10], "device_name": device_name or "",
              "engines": _engines, "reason": reason, "marked_at": _now,
              "state_version": CREDENTIAL_STATE_VERSION}
    try:
        _path = _credential_state_path()
        _path.parent.mkdir(parents=True, exist_ok=True)
        _tmp = str(_path) + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as _f:
            json.dump(_state, _f, ensure_ascii=False)
        os.replace(_tmp, _path)
    except Exception as _we:
        log.warning(f"credential terminal state persist failed: {_we}")
    log.error(
        f"{RUNTIME_CREDENTIAL_INVALID} credential rejected by server ({reason}): "
        f"device={device_name or '-'} engines={_engines} token_prefix={token[:10]}... "
        f"state_file={_credential_state_path()} — periodic re-registration stopped; "
        f"re-issue the credential on the console, update RUNTIME_TOKEN and restart "
        f"(or remove the state file to force one retry)")
    return True


def _credential_terminal_state_for(token: str) -> dict | None:
    token = str(token or "")
    try:
        import hashlib as _hashlib
        _h = _hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
    except Exception:
        return None
    try:
        with open(_credential_state_path(), "r", encoding="utf-8") as _f:
            _st = json.load(_f)
        if isinstance(_st, dict) and _st.get("token_hash") == _h:
            return _st
    except FileNotFoundError:
        return None
    except Exception:
        log.warning("credential terminal state file unreadable, treating as absent")
        return None
    return None


def _clear_credential_terminal() -> None:
    try:
        _path = _credential_state_path()
        if _path.exists():
            _path.unlink()
    except Exception as _ce:
        log.debug(f"credential terminal state clear failed: {_ce}")


def _retire_revoked_credential(reason: str) -> bool:
    from src.domains.runtime.engine.worker_retire import retire_unit
    retired = retire_unit(f"credential revoked ({reason})")
    if not retired:
        log.error(f"credential revoked ({reason}): worker unit was not retired; "
                  f"manual stop required")
    return retired


def _startup_credential_guard(token: str) -> dict | None:
    _st = _credential_terminal_state_for(token)
    if _st:
        if _credential_state_is_legacy(_st):
            log.info(
                f"{RUNTIME_CREDENTIAL_INVALID} legacy startup marker detected "
                f"(marked_at={_st.get('marked_at')}, reason={_st.get('reason')}); "
                f"clearing legacy marker and allowing one registration probe")
            _clear_credential_terminal()
            return None
        print(f"RUNTIME_TOKEN rejected previously ({_st.get('reason')}, marked at "
              f"{_st.get('marked_at')}); worker waiting for credential state reset. "
              f"Re-issue the credential and update RUNTIME_TOKEN, or reset the device "
              f"credential state from the console, or remove "
              f"{_credential_state_path()} to force one retry.", file=sys.stderr)
        log.error(
            f"{RUNTIME_CREDENTIAL_INVALID} startup blocked: token_prefix={token[:10]}... "
            f"was rejected at {_st.get('marked_at')} (reason={_st.get('reason')}); "
            f"no register attempt made")
    return _st


async def _wait_for_credential_reset(client, marker: dict, *, sleep=None) -> None:
    _sleep = asyncio.sleep if sleep is None else sleep
    interval = _credential_reset_poll_interval()
    while True:
        try:
            info = await client.whoami()
        except CredentialRevokedError:
            raise
        except Exception as _re:
            log.warning(f"credential state reset check failed: {_re}")
            info = {}
        if _credential_reset_supersedes(info or {}):
            log.info("credential reject state was reset by administrator; "
                     "clearing local marker and resuming registration")
            return
        if interval is None:
            log.warning(
                f"{RUNTIME_CREDENTIAL_INVALID} startup still blocked by local marker "
                f"(marked_at={marker.get('marked_at')}); "
                "RUNTIME_CREDENTIAL_RESET_POLL_SECONDS unset/invalid "
                "(pending measurement), polling disabled; exiting fail-closed")
            raise CredentialRevokedError(
                "credential reset poll interval unconfigured; startup blocked")
        log.warning(
            f"{RUNTIME_CREDENTIAL_INVALID} startup still blocked by local marker "
            f"(marked_at={marker.get('marked_at')}); waiting {interval:.0f}s for "
            f"administrator credential-state reset")
        await _sleep(interval)

import collections as _collections
import time as _time_mod
import threading as _threading
import subprocess as _subprocess
import datetime as _datetime
from src.domains.runtime.engine.child_process_ownership import (
    spawn_popen as _spawn_popen,
    release_popen as _release_popen,
)


_ACP_PROBE_TIMEOUT = 30
from src.domains.runtime.engine import probe_dispatch as _probe_dispatch


def _probe_engine_worker(engine_name: str, cli_path: str, deadline=None) -> dict:
    if deadline is None:
        return _probe_dispatch.probe_deep(engine_name, cli_path)
    return _probe_dispatch.probe_deep(engine_name, cli_path, deadline=deadline)


_ACP_PROMPT_TIMEOUT = 30


def _acp_probe_timeout() -> float:
    raw = (os.environ.get("RUNTIME_ACP_PROBE_TIMEOUT") or "").strip()
    if not raw:
        return float(_ACP_PROBE_TIMEOUT)
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"RUNTIME_ACP_PROBE_TIMEOUT={raw!r} not numeric, "
                    f"using default {_ACP_PROBE_TIMEOUT}s")
        return float(_ACP_PROBE_TIMEOUT)
    if not (5.0 <= val <= 300.0):
        log.warning(f"RUNTIME_ACP_PROBE_TIMEOUT={raw!r} out of range [5, 300], "
                    f"using default {_ACP_PROBE_TIMEOUT}s")
        return float(_ACP_PROBE_TIMEOUT)
    return val
_ACP_READ_MAX_LINES = 500

_win_acp_pumps: dict = {}


def _win_acp_queue(proc):
    import queue as _queue
    import threading as _threading

    key = id(proc)
    q = _win_acp_pumps.get(key)
    if q is not None:
        return q
    q = _queue.Queue()
    _win_acp_pumps[key] = q

    def _pump():
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                q.put(chunk)
        except Exception:
            pass
        finally:
            q.put(b"")

    _t = _threading.Thread(target=_pump, daemon=True, name="acp-probe-pump")
    _t.start()
    try:
        _win_acp_threads.setdefault(key, []).append(_t)
    except Exception:
        pass
    return q


def _win_acp_read_response(proc, send, buf, req_id: int, timeout: float):
    import json as _json
    import queue as _queue

    q = _win_acp_queue(proc)
    deadline = _time_mod.time() + timeout
    _lines = 0
    while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
        _remaining = max(deadline - _time_mod.time(), 0.0)
        try:
            _chunk = q.get(timeout=_remaining) if _remaining > 0 else q.get_nowait()
        except _queue.Empty:
            if proc.poll() is not None:
                return None
            continue
        if not _chunk:
            return None
        buf.extend(_chunk)
        while buf:
            _nl = buf.find(b"\n")
            if _nl < 0:
                if _time_mod.time() >= deadline:
                    return None
                break
            _raw = bytes(buf[:_nl])
            del buf[:_nl + 1]
            _lines += 1
            _line = _raw.strip().decode("utf-8", errors="replace")
            if not _line.startswith("{"):
                continue
            try:
                _msg = _json.loads(_line)
            except _json.JSONDecodeError:
                continue
            if "id" not in _msg or "method" in _msg:
                if "method" in _msg and "id" in _msg:
                    try:
                        send({"jsonrpc": "2.0", "id": _msg["id"], "result": {"optionId": ""}})
                    except Exception:
                        pass
                continue
            if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                return _msg
    return None


_win_acp_stderr: dict = {}
_win_acp_threads: dict = {}


def _win_acp_drain_stderr(proc):
    import threading as _threading

    key = id(proc)
    buf = _win_acp_stderr.get(key)
    if buf is not None:
        return buf
    buf = bytearray()
    _win_acp_stderr[key] = buf

    def _drain():
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    return
                buf.extend(chunk)
                if len(buf) > 16384:
                    del buf[:-16384]
        except Exception:
            return

    _t = _threading.Thread(target=_drain, daemon=True, name="acp-probe-stderr")
    _t.start()
    try:
        _win_acp_threads.setdefault(key, []).append(_t)
    except Exception:
        pass
    return buf


def _close_proc_pipes(proc, label: str = "") -> None:
    if proc is None:
        return
    for _name in ("stdin", "stdout", "stderr"):
        _stream = getattr(proc, _name, None)
        if _stream is None:
            continue
        try:
            _stream.close()
        except Exception:
            pass
    try:
        _win_acp_pumps.pop(id(proc), None)
        _win_acp_stderr.pop(id(proc), None)
    except Exception:
        pass
    try:
        for _t in _win_acp_threads.pop(id(proc), None) or []:
            try:
                if _t.is_alive():
                    _t.join(timeout=1.5)
                if _t.is_alive():
                    log.warning(f"acp probe reader thread still alive after join(1.5s): {_t.name}")
            except Exception:
                pass
    except Exception:
        pass


def _cleanup_probe_resources(proc, tmp_dir: str = "") -> None:
    try:
        if proc:
            try:
                _terminate_proc_tree(proc, grace=5.0)
            except Exception as _te:
                log.debug(f"probe proc cleanup failed: {type(_te).__name__}: {_te}")
            try:
                _close_proc_pipes(proc)
            except Exception as _ce:
                log.debug(f"probe proc pipe cleanup failed: {type(_ce).__name__}: {_ce}")
            try:
                _release_popen(proc)
            except Exception as _re:
                log.debug(f"probe proc release failed: {type(_re).__name__}: {_re}")
    finally:
        if tmp_dir:
            try:
                _shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception as _ce:
                log.debug(f"probe temp cwd cleanup skipped: {type(_ce).__name__}: {_ce}")


class _ProbeIOTimeout(RuntimeError):
    pass


def _probe_remaining(deadline) -> float | None:
    if deadline is None:
        return None
    return deadline - _time_mod.monotonic()


def _probe_step_timeout(default: float, deadline) -> float:
    _rem = _probe_remaining(deadline)
    if _rem is None:
        return float(default)
    return max(min(float(default), _rem), 0.0)


def _acp_default_deadline() -> float:
    return _time_mod.monotonic() + _acp_probe_timeout() * 3 + _ACP_PROMPT_TIMEOUT


def _acp_probe_deadline(deadline=None) -> float:
    _own = _acp_default_deadline()
    if deadline is None:
        return _own
    return min(float(deadline), _own)


def _send_bounded(proc, payload: bytes, timeout: float) -> None:
    if timeout <= 0:
        raise _ProbeIOTimeout("probe budget exhausted before stdin write")
    box: dict = {}

    def _write():
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except Exception as _we:
            box["err"] = _we

    _t = _threading.Thread(target=_write, daemon=True, name="acp-probe-send")
    _t.start()
    _t.join(timeout=max(float(timeout), 0.0))
    if _t.is_alive():
        log.warning("acp-probe-send writer still blocked after %.1fs; abandoning "
                    "(tree-kill will release it)", float(timeout))
        raise _ProbeIOTimeout(f"stdin write blocked > {timeout:.1f}s")
    if box.get("err") is not None:
        raise box["err"]


def _terminate_proc_tree(proc, grace: float = 5.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception as _pe:
        log.debug(f"probe proc poll failed: {type(_pe).__name__}: {_pe}")

    def _kill_tree():
        if os.name == "nt":
            try:
                _subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, stdin=_subprocess.DEVNULL, timeout=10,
                )
            except Exception as _ke:
                log.debug(f"taskkill /T pid={getattr(proc, 'pid', None)} failed: "
                          f"{type(_ke).__name__}: {_ke}")
        else:
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception as _ke:
                log.debug(f"killpg pid={getattr(proc, 'pid', None)} failed: "
                          f"{type(_ke).__name__}: {_ke}")
                try:
                    proc.terminate()
                except Exception as _te:
                    log.debug(f"terminate pid={getattr(proc, 'pid', None)} failed: {_te}")

    _kill_tree()
    try:
        proc.wait(timeout=grace)
        return
    except Exception as _we:
        log.debug(f"probe proc wait({grace}s) timed out: {type(_we).__name__}")
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(proc.pid), 9)
        except Exception:
            return
    else:
        try:
            _subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, stdin=_subprocess.DEVNULL, timeout=10,
            )
        except Exception:
            return
    try:
        proc.wait(timeout=2)
    except Exception as _we:
        log.warning(f"probe proc pid={getattr(proc, 'pid', None)} still alive after tree kill: "
                    f"{type(_we).__name__}")


def _acp_stderr_tail(proc, timeout: float = 1.0) -> str:
    try:
        if proc is None:
            return ""
        if os.name == "nt":
            _buf = _win_acp_stderr.get(id(proc)) or b""
            _text = bytes(_buf[-16384:]).decode("utf-8", "replace")
            return _text.strip().replace("\n", " | ")[-300:]
        import select as _sel
        _fd = proc.stderr.fileno()
        _deadline = _time_mod.time() + max(float(timeout), 0.0)
        _chunks: list[bytes] = []
        _total = 0
        while _total < 16384:
            _remaining = _deadline - _time_mod.time()
            if _remaining <= 0:
                break
            _ready, _, _ = _sel.select([_fd], [], [], _remaining)
            if not _ready:
                break
            _chunk = os.read(_fd, 65536)
            if not _chunk:
                break
            _chunks.append(_chunk)
            _total += len(_chunk)
        _text = b"".join(_chunks).decode("utf-8", "replace")
        return _text.strip().replace("\n", " | ")[-300:]
    except Exception as _e:
        log.debug(f"acp stderr tail unavailable: {type(_e).__name__}: {_e}")
        return ""


_PROBE_INTERVAL = resolve_probe_interval_seconds()

_PROBE_RETRY_BASE = float(os.environ.get("RUNTIME_PROBE_RETRY_BASE", "4"))
_PROBE_RETRY_MAX = float(os.environ.get("RUNTIME_PROBE_RETRY_MAX", "20"))
_PROBE_FIRST_WINDOW = float(os.environ.get("RUNTIME_PROBE_FIRST_WINDOW", "60"))

_FAST_DISCOVER_INTERVAL = float(os.environ.get("RUNTIME_FAST_DISCOVER_INTERVAL", "15"))
_REREGISTER_INTERVAL = float(os.environ.get("RUNTIME_REREGISTER_INTERVAL", "300"))

_PARTIAL_ID_REREGISTER_BACKOFF = float(
    os.environ.get("RUNTIME_PARTIAL_ID_REREGISTER_BACKOFF", "60"))

_AGENT_SILENT_TIMEOUTS = {"coding": 1200, "qa": 1200, "vod": 1200, "issue": 1200}
_DEFAULT_SILENT_WINDOW = 300

_worker_url_probe_cache: dict = {}
_worker_url_probe_lock = _threading.Lock()
_worker_probe_results: dict = {}
_worker_probe_lock = _threading.Lock()
_worker_probe_thread = None
_worker_probe_started = False
_last_sent_probe_fingerprint: dict = {}


def _acp_error_detail(resp: dict) -> str:
    err = (resp or {}).get("error") or {}
    if not isinstance(err, dict):
        return str(err)[:400]
    msg = str(err.get("message") or "")
    data = err.get("data")
    details = ""
    if isinstance(data, dict):
        details = str(data.get("details") or data.get("reason") or "")
    elif data:
        details = str(data)
    if details and details not in msg:
        return f"{msg} [details={details}]"[:400]
    return msg[:400]


def _format_no_done_event_message(result) -> str:
    _bits = []
    if isinstance(result, dict):
        try:
            _bits.append(f"result.keys()={sorted(result.keys())}")
        except Exception:
            _bits.append(f"result.keys()={list(result.keys())}")
        _sid = result.get("sandbox_id")
        _bits.append(f"sandbox_id={_sid if _sid not in (None, '') else 'null'}")
    _ctx = f" ({', '.join(_bits)})" if _bits else ""
    return f"no done event{_ctx}"


def _failure_stderr_hint(result) -> str:
    if not isinstance(result, dict):
        return ""
    _text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(result.get("stderr") or "")).strip()
    if not _text:
        return ""
    try:
        from src.domains.runtime.engine.payload_guard import redact as _redact
    except Exception:
        _redact = None
    return (_redact(_text) if _redact is not None else _text)[-2000:]


def _report_error_evidence(result) -> list:
    if not isinstance(result, dict):
        return []
    frames = list(result.get("error_frames") or [])
    diagnostics = list(result.get("diagnostics") or [])
    if not frames and not diagnostics:
        diagnostics = [{"message": str(e), "synthetic": True}
                       for e in (result.get("errors") or []) if str(e or "").strip()]
    return frames + diagnostics


def _probe_hermes_acp(cli_path: str, deadline=None) -> dict:
    if deadline is None:
        result = _probe_hermes_acp_once(cli_path)
    else:
        result = _probe_hermes_acp_once(cli_path, deadline=deadline)
    if result.get("status") == "fail" and bool(result.get("retryable")):
        _retry_deadline = deadline
        _rem = _probe_remaining(deadline)
        if _rem is not None and _rem <= 0:
            result["error"] = f"{result.get('error', '')} (retry skipped: probe budget exhausted)"
            return result
        if deadline is None:
            retry = _probe_hermes_acp_once(cli_path)
        else:
            retry = _probe_hermes_acp_once(cli_path, deadline=_retry_deadline)
        if retry.get("status") != "fail":
            _retry_suffix = (
                " (retried after stale probe session reset)"
                if result.get("retry_reason") == "stale_probe_session"
                else " (retried after cold-start timeout)")
            retry["output"] = (str(retry.get("output", "")) + _retry_suffix).strip()
            retry["latency"] = round(float(retry.get("latency", 0) or 0), 1)
            return retry
        retry["error"] = f"{retry.get('error', '')} | first attempt: {result.get('error', '')}"
        return retry
    return result


def _probe_state_base() -> str:
    try:
        from src.domains.runtime.engine.os_adapter import config_dir
        return config_dir()
    except Exception as _e:
        log.debug(f"probe state base unavailable: {type(_e).__name__}: {_e}")
        return ""


def _probe_session_state_path() -> str:
    base = _probe_state_base()
    if not base:
        return ""
    return os.path.join(base, "state", "probe-session.json")


def _probe_workspace_path() -> str:
    base = _probe_state_base()
    if not base:
        return ""
    return os.path.join(base, "probe-workspace")


def _probe_session_key(cli_path: str) -> str:
    return (cli_path or "").strip() or "hermes"


def _probe_session_fingerprint(cli_path: str) -> str:
    import hashlib as _hashlib
    import re as _re
    h = _hashlib.sha256()
    h.update((cli_path or "").encode("utf-8", errors="replace"))
    from src.kernel.hermes_home import hermes_home as _hermes_home_path
    hermes_home = _hermes_home_path()
    h.update(hermes_home.encode("utf-8", errors="replace"))
    names = {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "QWEN_API_KEY",
        "DASHSCOPE_API_KEY", "OPENROUTER_API_KEY",
    }
    for name in ("config.yaml", ".env"):
        fp = os.path.join(hermes_home, name)
        try:
            with open(fp, "rb") as _f:
                raw = _f.read()
        except OSError:
            continue
        h.update(name.encode("ascii"))
        h.update(raw)
        text = raw.decode("utf-8", errors="replace")
        for m in _re.finditer(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                text):
            names.add(m.group(1) or m.group(2))
        if name == ".env":
            for line in text.splitlines():
                m = _re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
                if m:
                    names.add(m.group(1))
    for k in sorted(names):
        val = os.environ.get(k)
        if val is not None:
            h.update(k.encode("utf-8", errors="replace"))
            h.update(b"=")
            h.update(val.encode("utf-8", errors="replace"))
            h.update(b"\0")
    return h.hexdigest()


def _probe_session_entry_load(cli_path: str) -> dict:
    import json as _json
    path = _probe_session_state_path()
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as _f:
            data = _json.load(_f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as _e:
        log.debug(f"probe session state unreadable ({path}): {type(_e).__name__}: {_e}")
        return {}
    if not isinstance(data, dict):
        return {}
    buckets = data.get("sessions")
    if not isinstance(buckets, dict):
        return {}
    entry = buckets.get(_probe_session_key(cli_path))
    return entry if isinstance(entry, dict) else {}


def _probe_extract_session_id(result) -> str:
    if not result or not isinstance(result, dict):
        return ""
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    meta = result.get("_meta", {})
    if isinstance(meta, dict):
        provenance = meta.get("hermes", {})
        if isinstance(provenance, dict):
            hp = provenance.get("sessionProvenance", {})
            if isinstance(hp, dict):
                sid = hp.get("acpSessionId") or hp.get("currentHermesSessionId")
                if sid:
                    return sid
    return ""


def _probe_session_id_load(cli_path: str) -> str:
    entry = _probe_session_entry_load(cli_path)
    sid = entry.get("sessionId")
    return sid if isinstance(sid, str) else ""


def _probe_session_state_write(path: str, data: dict) -> bool:
    import json as _json
    import tempfile as _tempfile
    parent = os.path.dirname(path)
    tmp = ""
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        _fd, tmp = _tempfile.mkstemp(
            dir=parent or ".", prefix=".probe-session-", suffix=".tmp")
        os.close(_fd)
        with open(tmp, "w", encoding="utf-8") as _f:
            _json.dump(data, _f)
        os.replace(tmp, path)
        tmp = ""
        return True
    except (OSError, TypeError, ValueError) as _e:
        log.debug(f"probe session state write failed ({path}): {type(_e).__name__}: {_e}")
        if tmp:
            try:
                os.unlink(tmp)
            except OSError as _ce:
                log.debug(f"probe session state tmp cleanup skipped: {type(_ce).__name__}: {_ce}")
        return False


def _probe_session_state_lock(path: str):
    import contextlib as _contextlib
    try:
        import fcntl as _fcntl
    except ImportError:
        _fcntl = None

    @_contextlib.contextmanager
    def _locked():
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if _fcntl is None:
            yield
            return
        fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            yield
        finally:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)

    return _locked()


def _probe_session_id_save(cli_path: str, session_id: str, fingerprint: str = "") -> bool:
    import json as _json
    if not session_id:
        return False
    path = _probe_session_state_path()
    if not path:
        return False
    _fp = fingerprint or _probe_session_fingerprint(cli_path)
    try:
        with _probe_session_state_lock(path):
            data: dict = {"version": 1, "sessions": {}}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as _f:
                        _existing = _json.load(_f)
                    if isinstance(_existing, dict) and isinstance(_existing.get("sessions"), dict):
                        data["sessions"].update(_existing["sessions"])
                except (OSError, ValueError) as _e:
                    log.debug(f"probe session state merge skipped ({path}): "
                              f"{type(_e).__name__}: {_e}")
            data["sessions"][_probe_session_key(cli_path)] = {
                "sessionId": session_id,
                "fingerprint": _fp,
                "updatedAt": _time_mod.strftime("%Y-%m-%dT%H:%M:%SZ", _time_mod.gmtime()),
            }
            return _probe_session_state_write(path, data)
    except OSError as _e:
        log.debug(f"probe session state not writable ({path}): {type(_e).__name__}: {_e}")
        return False


def _probe_session_id_delete(cli_path: str) -> bool:
    import json as _json
    path = _probe_session_state_path()
    if not path or not os.path.exists(path):
        return False
    key = _probe_session_key(cli_path)
    try:
        with _probe_session_state_lock(path):
            try:
                with open(path, "r", encoding="utf-8") as _f:
                    data = _json.load(_f)
            except FileNotFoundError:
                return False
            except (OSError, ValueError) as _e:
                log.debug(f"probe session state unreadable on delete ({path}): "
                          f"{type(_e).__name__}: {_e}")
                return False
            if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
                return False
            if key not in data["sessions"]:
                return False
            data["sessions"].pop(key, None)
            return _probe_session_state_write(path, data)
    except OSError as _e:
        log.debug(f"probe session state delete failed ({path}): {type(_e).__name__}: {_e}")
        return False


def _probe_workspace_ensure() -> tuple:
    import tempfile as _tempfile
    fixed = _probe_workspace_path()
    if fixed:
        try:
            os.makedirs(fixed, exist_ok=True)
            return fixed, False
        except OSError as _e:
            log.debug(f"probe workspace unavailable ({fixed}): {type(_e).__name__}: {_e}")
    return _tempfile.mkdtemp(prefix="hermes-probe-"), True


def _probe_hermes_acp_once(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil

    agent_cmd = cli_path or _shutil.which("hermes") or _shutil.which("hermes.cmd")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "hermes CLI not found",
                "retryable": False}

    start = _time_mod.time()
    _probe_fp = _probe_session_fingerprint(agent_cmd)
    proc = None
    _probe_cwd = ""
    _probe_cwd_is_temp = False
    _session_step = "session/new"
    try:
        proc = _spawn_popen(
            [agent_cmd, "acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        if os.name == "nt":
            _win_acp_drain_stderr(proc)

        _deadline = _acp_probe_deadline(deadline)

        import select as _sel

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(), _deadline))

        _fd = proc.stdout.fileno()
        if os.name != "nt":
            os.set_blocking(_fd, False)
        _buf = bytearray()

        def _read_response(req_id: int, timeout: float) -> dict | None:
            if os.name == "nt":
                return _win_acp_read_response(proc, _send, _buf, req_id, timeout)
            deadline = _time_mod.time() + timeout
            _lines = 0
            while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
                _remaining = max(deadline - _time_mod.time(), 0)
                _ready, _, _ = _sel.select([_fd], [], [], _remaining)
                if not _ready:
                    return None
                try:
                    _chunk = os.read(_fd, 65536)
                except BlockingIOError:
                    continue
                if not _chunk:
                    return None
                _buf.extend(_chunk)
                while _buf:
                    _nl = _buf.find(b"\n")
                    if _nl < 0:
                        if _time_mod.time() >= deadline:
                            return None
                        break
                    _raw = bytes(_buf[:_nl])
                    del _buf[:_nl + 1]
                    _lines += 1
                    _line = _raw.strip().decode("utf-8", errors="replace")
                    if not _line.startswith("{"):
                        continue
                    try:
                        _msg = _json.loads(_line)
                    except _json.JSONDecodeError:
                        continue
                    if "id" not in _msg or "method" in _msg:
                        if "method" in _msg and "id" in _msg:
                            _send({"jsonrpc": "2.0", "id": _msg["id"],
                                   "result": {"optionId": ""}})
                        continue
                    if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                        return _msg
            return None

        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1,
                          "clientInfo": {"name": "grape-probe", "version": "1.0"},
                          "capabilities": {}}})
        _step_timeout = _probe_step_timeout(_acp_probe_timeout(), _deadline)
        _init_resp = _read_response(1, _step_timeout)
        if not _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _stderr = _acp_stderr_tail(proc)
            _terminate_proc_tree(proc)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP initialize no response: {_stderr}",
                    "retryable": True}
        if "error" in _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _init_resp["error"].get("message", str(_init_resp["error"]))[:200]
            return {"status": "fail", "latency": latency,
                    "error": f"ACP initialize error: {_err}", "retryable": False}

        _probe_cwd, _probe_cwd_is_temp = _probe_workspace_ensure()
        _sid = ""
        _persisted_sid = _probe_session_id_load(agent_cmd)
        _persisted_entry = _probe_session_entry_load(agent_cmd) if _persisted_sid else {}
        _persisted_fp = str(_persisted_entry.get("fingerprint") or "")
        if _persisted_sid and _persisted_fp and _persisted_fp != _probe_fp:
            log.info(f"hermes probe credential/config fingerprint changed for {agent_cmd}; "
                     f"discarding persisted session before resume")
            _probe_session_id_delete(agent_cmd)
            _persisted_sid = ""
            _persisted_fp = ""
        if _persisted_sid:
            _send({"jsonrpc": "2.0", "id": 2, "method": "session/resume",
                   "params": {"cwd": _probe_cwd, "sessionId": _persisted_sid,
                              "mcpServers": []}})
            _resume_resp = _read_response(
                2, _probe_step_timeout(_acp_probe_timeout(), _deadline))
            if _resume_resp and "error" not in _resume_resp:
                _sid = _probe_extract_session_id(_resume_resp.get("result"))
            if _sid:
                _session_step = "session/resume"
            else:
                _why = "no response" if not _resume_resp else (
                    _acp_error_detail(_resume_resp) if "error" in _resume_resp
                    else "response missing sessionId")
                log.debug(f"hermes probe session/resume unavailable ({_why}); "
                          f"falling back to session/new")
        if not _sid:
            _send({"jsonrpc": "2.0", "id": 3, "method": "session/new",
                   "params": {"cwd": _probe_cwd, "mcpServers": []}})
            _new_resp = _read_response(
                3, _probe_step_timeout(_acp_probe_timeout(), _deadline))
            if not _new_resp or "error" in _new_resp:
                latency = round(_time_mod.time() - start, 1)
                _err = "no response" if not _new_resp else _acp_error_detail(_new_resp)
                return {"status": "fail", "latency": latency,
                        "error": f"ACP session/new: {_err}",
                        "retryable": not _new_resp}
            _sid = _probe_extract_session_id(_new_resp.get("result"))
            if not _sid:
                latency = round(_time_mod.time() - start, 1)
                return {"status": "fail", "latency": latency,
                        "error": "ACP session/new: response missing sessionId",
                        "retryable": False}
            _probe_session_id_save(agent_cmd, _sid, _probe_fp)

        _send({"jsonrpc": "2.0", "id": 4, "method": "session/prompt",
               "params": {"sessionId": _sid,
                          "prompt": [{"type": "text", "text": "hi"}]}})
        _prompt_resp = _read_response(4, _probe_step_timeout(_ACP_PROMPT_TIMEOUT, _deadline))
        if not _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _stderr = _acp_stderr_tail(proc)
            _terminate_proc_tree(proc)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP prompt no response (provider/model unreachable?): {_stderr}",
                    "retryable": True}
        if "error" in _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _acp_error_detail(_prompt_resp)
            _tail = _acp_stderr_tail(proc)
            if _tail:
                _err = f"{_err} | stderr: {_tail}"
            _stale_reuse = _session_step == "session/resume"
            _retry_fresh = False
            if _stale_reuse:
                if not _persisted_fp or _persisted_fp != _probe_fp:
                    log.info(f"hermes probe stale session/resume rejected ({_err[:160]}); "
                             f"discarding bucket for {agent_cmd} and retrying fresh session")
                    _probe_session_id_delete(agent_cmd)
                    _retry_fresh = True
                else:
                    log.info("hermes probe resumed session prompt failed with matching "
                             "credential fingerprint; keeping session to avoid session churn")
            _fail = {"status": "fail", "latency": latency,
                     "error": f"ACP prompt error: {_err}", "retryable": _retry_fresh}
            if _retry_fresh:
                _fail["retry_reason"] = "stale_probe_session"
            return _fail

        latency = round(_time_mod.time() - start, 1)
        _stop = (_prompt_resp.get("result") or {}).get("stopReason", "unknown")
        if _stop == "refusal":
            return {"status": "refused", "latency": latency, "error": "",
                    "output": f"ACP initialize+{_session_step}+prompt refused (stopReason=refusal)"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": f"ACP initialize+{_session_step}+prompt ok (stopReason={_stop})"}

    except _ProbeIOTimeout as e:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency,
                "error": f"ACP probe I/O timeout: {e}", "retryable": False}
    except _subprocess.TimeoutExpired:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency,
                "error": f"timeout ({_acp_probe_timeout() + _ACP_PROMPT_TIMEOUT}s)",
                "retryable": True}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "hermes CLI not found",
                "retryable": False}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}", "retryable": False}
        return {"status": "fail", "latency": latency, "error": _msg, "retryable": False}
    except Exception as e:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency, "error": str(e)[:200],
                "retryable": False}
    finally:
        _cleanup_probe_resources(proc, _probe_cwd if _probe_cwd_is_temp else "")




def _probe_hwcloud_acp(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil

    agent_cmd = cli_path or _shutil.which("hwcloud") or _shutil.which("hwcloud.cmd")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "hwcloud CLI not found"}

    start = _time_mod.time()
    proc = None
    _probe_cwd = ""
    try:
        proc = _spawn_popen(
            [agent_cmd, "serve", "--acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        if os.name == "nt":
            _win_acp_drain_stderr(proc)

        _deadline = _acp_probe_deadline(deadline)

        import select as _sel

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(), _deadline))

        _fd = proc.stdout.fileno()
        if os.name != "nt":
            os.set_blocking(_fd, False)
        _probe_buf = bytearray()

        def _read_response(req_id: int, timeout: float) -> dict | None:
            if os.name == "nt":
                return _win_acp_read_response(proc, _send, _probe_buf, req_id, timeout)
            deadline = _time_mod.time() + timeout
            _lines = 0
            while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
                _ready, _, _ = _sel.select([_fd], [], [], 0.3)
                if not _ready:
                    if proc.poll() is not None:
                        return None
                    continue
                try:
                    _chunk = os.read(_fd, 65536)
                except BlockingIOError:
                    continue
                if not _chunk:
                    return None
                _probe_buf.extend(_chunk)
                while _probe_buf:
                    _nl = _probe_buf.find(b"\n")
                    if _nl < 0:
                        if _time_mod.time() >= deadline:
                            return None
                        break
                    _raw = bytes(_probe_buf[:_nl])
                    del _probe_buf[:_nl + 1]
                    _lines += 1
                    _line = _raw.strip().decode("utf-8", errors="replace")
                    if not _line.startswith("{"):
                        continue
                    try:
                        _msg = _json.loads(_line)
                    except _json.JSONDecodeError:
                        continue
                    if "id" not in _msg or "method" in _msg:
                        if "method" in _msg and "id" in _msg:
                            _send({"jsonrpc": "2.0", "id": _msg["id"],
                                   "result": {"outcome": {"outcome": "cancelled"}}})
                        continue
                    if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                        return _msg
            return None

        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1,
                          "clientInfo": {"name": "grape-probe", "version": "1.0"},
                          "capabilities": {}}})
        _step_timeout = _probe_step_timeout(_acp_probe_timeout(), _deadline)
        _init_resp = _read_response(1, _step_timeout)
        if not _init_resp or "error" in _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = "no response" if not _init_resp else _acp_error_detail(_init_resp)
            return {"status": "fail", "latency": latency, "error": f"ACP initialize: {_err}"}

        import tempfile as _tempfile
        _probe_cwd = _tempfile.mkdtemp(prefix="hwcloud-probe-")
        _send({"jsonrpc": "2.0", "id": 2, "method": "session/new",
               "params": {"cwd": _probe_cwd, "mcpServers": []}})
        _new_resp = _read_response(2, _step_timeout)
        if not _new_resp or "error" in _new_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = "no response" if not _new_resp else _acp_error_detail(_new_resp)
            return {"status": "fail", "latency": latency, "error": f"ACP session/new: {_err}"}
        _sid = (_new_resp.get("result") or {}).get("sessionId", "")

        _send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
               "params": {"sessionId": _sid,
                          "prompt": [{"type": "text", "text": "hi"}]}})
        _prompt_resp = _read_response(3, _probe_step_timeout(_ACP_PROMPT_TIMEOUT, _deadline))
        if not _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP prompt no response (provider/model unreachable?): {_acp_stderr_tail(proc)}"}
        if "error" in _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _prompt_resp["error"].get("message", str(_prompt_resp["error"]))[:200]
            return {"status": "fail", "latency": latency, "error": f"ACP prompt error: {_err}"}

        latency = round(_time_mod.time() - start, 1)
        _stop = (_prompt_resp.get("result") or {}).get("stopReason", "unknown")
        if _stop == "refusal":
            return {"status": "refused", "latency": latency, "error": "",
                    "output": "ACP initialize+session/new+prompt refused (stopReason=refusal)"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": f"ACP initialize+session/new+prompt ok (stopReason={_stop})"}

    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "hwcloud CLI not found"}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency, "error": str(e)[:200]}
    finally:
        _cleanup_probe_resources(proc, _probe_cwd)



def _probe_aishell_dsh_acp(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil
    import subprocess as _subprocess
    import threading as _threading
    import queue as _queue
    import tempfile as _tempfile

    from src.domains.runtime.engine.os_adapter import find_cli as _find_cli
    agent_cmd = cli_path or _find_cli("aishell")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "aishell CLI not found"}

    start = _time_mod.time()
    proc = None
    try:
        proc = _spawn_popen(
            [agent_cmd, "acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        lines: "_queue.Queue" = _queue.Queue()

        def _reader():
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    lines.put(line.decode("utf-8", errors="replace").strip())
            except Exception:
                pass
            finally:
                lines.put(None)

        _threading.Thread(target=_reader, daemon=True).start()

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(),
                                              _acp_probe_deadline(deadline)))

        _next_id = [0]

        def _reject_undeclared(raw: dict) -> None:
            if "method" in raw and "id" in raw:
                _send({"jsonrpc": "2.0", "id": raw["id"],
                       "error": {"code": -32601,
                                 "message": f"method not found: {raw.get('method', '')}"}})

        def _rpc(method: str, params: dict | None, timeout: float) -> tuple[dict | None, str | None]:
            _next_id[0] += 1
            rid = _next_id[0]
            msg = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                msg["params"] = params
            try:
                _send(msg)
            except Exception as e:
                return None, f"write {method}: {e}"
            deadline = _time_mod.time() + timeout
            while _time_mod.time() < deadline:
                if proc.poll() is not None:
                    return None, f"{method}: process exited"
                try:
                    item = lines.get(timeout=0.3)
                except _queue.Empty:
                    continue
                if item is None:
                    return None, f"{method}: stdout EOF"
                try:
                    raw = _json.loads(item)
                except _json.JSONDecodeError:
                    continue
                if "method" in raw:
                    _reject_undeclared(raw)
                    continue
                if raw.get("id") != rid:
                    continue
                if "error" in raw:
                    err = raw["error"]
                    return None, err.get("message", str(err))[:200]
                return raw.get("result") or {}, None
            return None, f"{method} timeout after {timeout}s"

        result, err = _rpc("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-probe", "version": "0.1.0"},
            "clientCapabilities": {},
        }, 30)
        if err:
            return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                    "error": f"initialize: {err}"}
        version = ((result or {}).get("agentInfo") or {}).get("version", "")

        result, err = _rpc("session/new", {"cwd": _tempfile.gettempdir(), "mcpServers": []}, 30)
        if err:
            return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                    "error": f"session/new: {err}"}
        sid = (result or {}).get("sessionId", "")

        for opt in (result or {}).get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            cur = opt.get("currentValue", "")
            if cur and cur != '["aishell","trial"]':
                break
            picked = ""
            for g in (opt.get("options") or []):
                for item in (g.get("options") or [] if isinstance(g, dict) else []):
                    v = item.get("value", "") if isinstance(item, dict) else ""
                    if v and v != '["aishell","trial"]':
                        picked = v
                        break
                if picked:
                    break
            if picked:
                _, err = _rpc("session/set_config_option", {
                    "sessionId": sid, "configId": "model", "value": picked}, 20)
                if err:
                    return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                            "error": f"set_config_option: {err}"}
            break

        _prompt_id = _next_id[0] + 1
        _next_id[0] += 1
        _send({"jsonrpc": "2.0", "id": _prompt_id, "method": "session/prompt",
               "params": {"sessionId": sid,
                          "prompt": [{"type": "text", "text": "只回复 ok"}]}})
        deadline = _time_mod.time() + 60
        stop_reason = ""
        while _time_mod.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                item = lines.get(timeout=0.3)
            except _queue.Empty:
                continue
            if item is None:
                break
            try:
                raw = _json.loads(item)
            except _json.JSONDecodeError:
                continue
            if "method" in raw:
                _reject_undeclared(raw)
                continue
            if raw.get("id") == _prompt_id:
                if "error" in raw:
                    return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                            "error": f"prompt: {raw['error'].get('message', '')[:200]}"}
                stop_reason = (raw.get("result") or {}).get("stopReason", "")
                break

        latency = round(_time_mod.time() - start, 1)
        if stop_reason == "end_turn":
            out = {"status": "ok", "latency": latency}
            if version:
                out["version"] = version
            return out
        return {"status": "fail", "latency": latency,
                "error": f"prompt stopReason={stop_reason or 'none'}"}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                "error": str(e)[:200]}
    finally:
        _cleanup_probe_resources(proc)


def _attach_backend_capability(result: dict, engine_name: str) -> dict:
    try:
        from src.domains.runtime.engine.backend_capability import (
            STATUS_AVAILABLE, status_from_probe)
        ps = str(result.get("status") or "").lower()
        if ps == "ok":
            status = STATUS_AVAILABLE
        else:
            status = status_from_probe(engine_name, ps, result.get("error", ""))
        result["backend_status"] = status
        result["backend_reason"] = ("" if status == STATUS_AVAILABLE
                                    else str(result.get("error") or "")[:240])
    except Exception as e:
        result.setdefault("backend_status", "unknown")
        result.setdefault("backend_reason", f"capability mapping failed: {e}"[:240])
    return result


def _probe_backoff_seconds(fail_streak: int, base: float | None = None,
                           cap: float | None = None) -> float:
    _b = _PROBE_RETRY_BASE if base is None else base
    _c = _PROBE_RETRY_MAX if cap is None else cap
    if fail_streak <= 0:
        return 0.0
    return min(_b * (2 ** (fail_streak - 1)), _c)


def _probe_first_window_plan(window: float | None = None, base: float | None = None,
                             cap: float | None = None) -> list:
    _w = _PROBE_FIRST_WINDOW if window is None else window
    _plan = [0.0]
    _t = 0.0
    _streak = 0
    while True:
        _streak += 1
        _next = _t + _probe_backoff_seconds(_streak, base=base, cap=cap)
        if _next > _w:
            break
        _plan.append(_next)
        _t = _next
    return _plan


def _probe_engines_first_window(engines, reason: str = "install", window: float | None = None,
                                probe_fn=None, sleep_fn=None, now_fn=None) -> dict:
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    engines = filter_excluded(engines, entry="worker_first_window")
    _w = _PROBE_FIRST_WINDOW if window is None else window
    _probe = probe_fn or (lambda eng: _probe_engine_worker(eng["name"], eng.get("cli_path", "")))
    _sleep = sleep_fn or _time_mod.sleep
    _now = now_fn or _time_mod.monotonic
    _iso = lambda: _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"

    results = {}
    pending = {}
    for eng in engines or []:
        _name = eng.get("name") or ""
        if not _name:
            continue
        if not eng.get("installed"):
            _skip_res = {"status": "skip", "latency": 0, "last_probe": _iso(),
                         "error": "not installed"}
            results[_name] = _attach_backend_capability(_skip_res, _name)
            continue
        pending[_name] = eng

    if pending:
        log.info(f"worker engine probe (first window/{reason}): probing {sorted(pending)} immediately "
                 f"(retry backoff base={_PROBE_RETRY_BASE}s cap={_PROBE_RETRY_MAX}s window={_w}s)")
    _t0 = _now()
    _plan = _probe_first_window_plan(window=_w)
    _attempt = 0
    try:
        for _idx, _point in enumerate(_plan):
            _attempt += 1
            for _name in list(pending):
                _res = None
                try:
                    _res = dict(_probe(pending[_name]) or {})
                except Exception as _pe:
                    _res = {"status": "fail", "latency": 0,
                            "reason": _probe_dispatch._classify_probe_failure(str(_pe)),
                            "error": str(_pe)[:200]}
                _attach_backend_capability(_res, _name)
                _res["last_probe"] = _iso()
                results[_name] = _res
                if _res.get("status") == "ok":
                    pending.pop(_name, None)
            if not pending:
                break
            if _idx + 1 >= len(_plan):
                log.info(f"worker engine probe (first window/{reason}): {sorted(pending)} still not ok "
                         f"after {_now() - _t0:.0f}s ({_attempt} attempts), "
                         f"hand over to periodic probe ({_PROBE_INTERVAL}s)")
                break
            _delay = _plan[_idx + 1] - _point
            if (_now() - _t0) + _delay > _w:
                log.info(f"worker engine probe (first window/{reason}): {sorted(pending)} still not ok "
                         f"after {_now() - _t0:.0f}s, hand over to periodic probe ({_PROBE_INTERVAL}s)")
                break
            _sleep(_delay)
    except Exception as _we:
        log.warning(f"worker engine probe (first window/{reason}) error: {_we}")
    finally:
        try:
            with _worker_probe_lock:
                _worker_probe_results.update(results)
        except Exception:
            pass
    return results


def _start_first_probe_window(engines, reason: str = "install"):
    _list = [e for e in (engines or []) if e.get("name")]
    if not _list:
        return None
    _t = _threading.Thread(target=_probe_engines_first_window, args=(_list,),
                           kwargs={"reason": reason}, daemon=True,
                           name="worker-engine-first-probe")
    _t.start()
    return _t


def _new_engines(prev_installed, installed) -> list:
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    _prev = {e.get("name") for e in (prev_installed or []) if e.get("name")}
    return [e for e in filter_excluded(installed, entry="worker_new_engines")
            if e.get("name") and e.get("installed") and e.get("name") not in _prev]


def _probe_after_reregister(prev_installed, installed):
    try:
        _new = _new_engines(prev_installed, installed)
        if not _new:
            return []
        log.info(f"worker engine probe: newly installed engine(s) {[e['name'] for e in _new]} "
                 f"detected on re-register, triggering first probe window immediately")
        _start_first_probe_window(_new, reason="install")
        return _new
    except Exception as e:
        log.warning(f"worker first-probe after re-register failed: {e}")
        return []


def _scan_installed_cheap() -> list:
    from src.domains.runtime.engine.registry import discover_runtimes
    from src.domains.runtime.agents.executor import local_discovery_bypass
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    with local_discovery_bypass():
        rows = discover_runtimes() or []
    return [{"name": r.get("name"), "installed": bool(r.get("installed")),
             "cli_path": r.get("cli_path") or ""}
            for r in filter_excluded(rows, entry="worker_cheap_scan") if r.get("name")]


def _is_cloud_worker_mode() -> bool:
    if (os.environ.get("GRAPE_RUNTIME_MODE", "") or "").strip().lower() == "cloud_worker":
        return True
    return bool((os.environ.get("CLOUD_WORKER_PROVIDER", "") or "").strip())


_PROVIDER_CHECK_STATE: dict = {}
_PROVIDER_CHECK_STATE_MAX = 128
_PROVIDER_CHECK_ERROR_INTERVAL_S = 3600.0


def _provider_check_redact(value) -> str:
    import re
    from urllib.parse import urlsplit, urlunsplit
    text = str(value or "").strip()
    if not text:
        return ""

    def _clean_url(match) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in ").,;'\"<>]":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        try:
            parts = urlsplit(raw)
            host = parts.hostname or ""
            try:
                port = parts.port
            except ValueError:
                port = None
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            if port:
                host = f"{host}:{port}"
            cleaned = urlunsplit((parts.scheme, host, parts.path, "", ""))
            return cleaned + trailing
        except Exception:
            return "***" + trailing

    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>'\"]+", _clean_url, text)
    text = re.sub(r"(?i)\bauthorization\b\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?(?:\"[^\"]*\"|'[^']*'|\S+)",
                  "authorization=***", text)
    text = re.sub(r"(?i)\b(api[_-]?key|access[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
                  r"\1=***", text)
    text = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer ***", text)
    text = re.sub(r"(?i)sk-[a-z0-9_-]{6,}", "sk-***", text)
    return text[:160]


def _provider_check_target(engine_name: str, state: dict) -> tuple:
    state = state if isinstance(state, dict) else {}
    engine = str(engine_name or "").strip().lower()
    gateway = _provider_check_redact(state.get("provider") or "")
    source = _provider_check_redact(state.get("source") or "")
    return engine, gateway, source


def _provider_check_evict(now: float) -> None:
    ttl = _PROVIDER_CHECK_ERROR_INTERVAL_S * 24
    for stale_key, stale in list(_PROVIDER_CHECK_STATE.items()):
        if now - float(stale.get("seen_at") or 0.0) > ttl:
            _PROVIDER_CHECK_STATE.pop(stale_key, None)
    while len(_PROVIDER_CHECK_STATE) > _PROVIDER_CHECK_STATE_MAX:
        oldest = min(_PROVIDER_CHECK_STATE,
                     key=lambda k: float(_PROVIDER_CHECK_STATE[k].get("seen_at") or 0.0))
        _PROVIDER_CHECK_STATE.pop(oldest, None)


def _provider_check_log_failure(engine_name: str, state: dict) -> None:
    now = _time_mod.monotonic()
    _provider_check_evict(now)
    engine, gateway, source = _provider_check_target(engine_name, state)
    key = (engine, gateway, source)
    engine_key = ("engine", engine)
    engine_entry = _PROVIDER_CHECK_STATE.get(engine_key)
    flipped = engine_entry is None or bool(engine_entry.get("ok"))
    entry = _PROVIDER_CHECK_STATE.get(key)
    same_cause_recent = bool(
        entry is not None and not entry.get("ok")
        and now - float(entry.get("error_at") or 0.0) < _PROVIDER_CHECK_ERROR_INTERVAL_S)
    reason = _provider_check_redact((state or {}).get("reason") or "")
    if flipped or not same_cause_recent:
        log.error(f"[provider-check] {engine} rejected healthy registration: "
                  f"gateway={gateway or '-'} source={source or '-'} {reason[:240]}")
        error_at = now
    else:
        log.warning(f"[provider-check] {engine} provider still unusable: "
                    f"gateway={gateway or '-'} source={source or '-'} {reason[:240]}")
        error_at = float(entry.get("error_at") or now)
    _PROVIDER_CHECK_STATE[key] = {"ok": False, "error_at": error_at, "seen_at": now}
    _PROVIDER_CHECK_STATE[engine_key] = {"ok": False, "seen_at": now}
    _provider_check_evict(now)


def _provider_check_log_available(engine_name: str, state: dict) -> None:
    now = _time_mod.monotonic()
    engine, gateway, source = _provider_check_target(engine_name, state)
    engine_key = ("engine", engine)
    engine_entry = _PROVIDER_CHECK_STATE.get(engine_key)
    if engine_entry is not None and not engine_entry.get("ok"):
        log.info(f"[provider-check] {engine} provider recovered: "
                 f"gateway={gateway or '-'} source={source or '-'}")
    _PROVIDER_CHECK_STATE[(engine, gateway, source)] = {"ok": True, "seen_at": now}
    _PROVIDER_CHECK_STATE[engine_key] = {"ok": True, "seen_at": now}
    _provider_check_evict(now)


EMPTY_IDS_WARN_INTERVAL_DEFAULT = 60.0


def _empty_ids_warn_interval() -> float:
    _raw = (os.environ.get("RUNTIME_EMPTY_IDS_WARN_INTERVAL", "") or "").strip()
    if _raw:
        try:
            _v = float(_raw)
            if _v > 0:
                return _v
        except (TypeError, ValueError):
            pass
    return EMPTY_IDS_WARN_INTERVAL_DEFAULT


_REREGISTER_ANCHOR = "_grape_runtime_reregister_event_total"
_reregister_event_total = None


try:
    _reregister_event_total = _obs_counter_mod.register(
        _REREGISTER_ANCHOR,
        "grape_runtime_reregister_event_total",
        "worker re-register events by event/trigger/result (issue #7470)",
        ["event", "trigger", "result"])
except Exception as _e:
    _reregister_event_total = None
    log.warning(f"reregister event counter unavailable: {type(_e).__name__}: {_e}")


def metrics_reregister(event: str, trigger: str = "", result: str = "") -> None:
    _obs_counter_mod.increment(
        _reregister_event_total, event=event, trigger=trigger or "unknown",
        result=result or "unknown")


def _fast_install_triggered(installed, scan_fn=None) -> list:
    if scan_fn is None and _is_cloud_worker_mode():
        return []
    try:
        _scan = scan_fn() if scan_fn is not None else _scan_installed_cheap()
    except Exception as e:
        log.warning(f"worker engine discovery (cheap scan) failed: {e}")
        return []
    return _new_engines(installed, _scan)


def _register_partial_ids(client) -> list:
    raw = getattr(client, "last_register_invalid_ids", None)
    return [str(x) for x in raw] if isinstance(raw, (list, tuple, set)) else []


async def _recover_orphans(client, rids, *, phase: str) -> None:
    for rid in rids:
        try:
            info = await client.recover_orphans(rid)
        except Exception as e:
            log.warning(f"{phase} orphan sweep rid={rid} failed: {e}")
            continue
        info = info if isinstance(info, dict) else {}
        log.info(f"{phase} orphan sweep rid={rid}: recovered={info.get('recovered', 0)} "
                 f"force_failed={info.get('force_failed', 0)} "
                 f"skipped_active={info.get('skipped_active', 0)} "
                 f"skipped_young={info.get('skipped_young', 0)}")


async def _reregister_cycle(client, installed, device_name, *, now, last_reregister,
                            last_fast_scan, cli_version: str = "", force: bool = False,
                            fast_interval: float | None = None,
                            reregister_interval: float | None = None,
                            scan_fn=None, reregister_fn=None, probe_fn=None) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.reregister.cycle", {
            "force": bool(force),
            "engine_count": len(installed or []),
    }), feature_profile({"feature": "runtime.reregister", "operation": "cycle"}):
        return await _reregister_cycle_impl(
            client, installed, device_name, now=now,
            last_reregister=last_reregister, last_fast_scan=last_fast_scan,
            cli_version=cli_version, force=force, fast_interval=fast_interval,
            reregister_interval=reregister_interval, scan_fn=scan_fn,
            reregister_fn=reregister_fn, probe_fn=probe_fn)


async def _reregister_cycle_impl(client, installed, device_name, *, now, last_reregister,
                                 last_fast_scan, cli_version: str = "", force: bool = False,
                                 fast_interval: float | None = None,
                                 reregister_interval: float | None = None,
                                 scan_fn=None, reregister_fn=None, probe_fn=None) -> dict:
    _fast_iv = _FAST_DISCOVER_INTERVAL if fast_interval is None else fast_interval
    _rr_iv = _REREGISTER_INTERVAL if reregister_interval is None else reregister_interval
    _state = {"did": False, "triggered_by": "", "ok": True,
              "runtime_ids": None, "engine_by_rid": None, "installed": installed,
              "partial_invalid_ids": [],
              "last_reregister": last_reregister, "last_fast_scan": last_fast_scan}

    _periodic = (now - last_reregister) >= _rr_iv
    _install_event = False
    if not (force or _periodic) and (now - last_fast_scan) >= _fast_iv:
        _state["last_fast_scan"] = now
        _install_event = bool(_fast_install_triggered(installed, scan_fn=scan_fn))
        if _install_event:
            log.info(f"worker engine discovery: new engine installed after startup "
                     f"({(_fast_iv)}s cadence), re-registering immediately")
    if not (force or _periodic or _install_event):
        return _state
    if force and _credential_gateway_retry_pending(client, now):
        _state["ok"] = False
        _state["gateway_403_backoff_pending"] = True
        return _state

    _state.update({"did": True,
                   "triggered_by": "forced" if force else ("periodic" if _periodic else "install")})
    from src.kernel.otel import annotate_current_span as _annotate_span
    _annotate_span(trigger=_state["triggered_by"],
                   engine_count=len(installed or []))
    log.info("runtime_reregister_event: " + json.dumps({
        "event": "reregister_trigger", "trigger": _state["triggered_by"],
        "engine_count": len(installed or [])}))
    metrics_reregister("reregister_trigger", trigger=_state["triggered_by"])
    _rereg = reregister_fn or _reregister
    _prev_http_error = getattr(client, "last_http_error", None)
    try:
        _rr = await _rereg(client, installed, device_name, cli_version=cli_version)
    except CredentialRevokedError:
        _note_credential_invalid(client, device_name, installed,
                                 reason="401 credential revoked")
        raise
    if _rr is None:
        _state["ok"] = False
        _err = getattr(client, "last_http_error", None)
        _last_status = 0
        _last_text = ""
        if _err is not None and _err is not _prev_http_error:
            try:
                _last_status = int((_err or {}).get("status") or 0)
            except (TypeError, ValueError):
                _last_status = 0
            _last_text = str((_err or {}).get("text") or "")
        _last_kind = _register_rejection_kind(_last_status, _last_text)
        if _last_kind == "credential_rejected":
            _note_credential_invalid(client, device_name, installed,
                                     reason=f"{_last_status} credential rejected")
            raise CredentialRevokedError(f"register rejected with HTTP {_last_status}")
        if _last_kind == "gateway_403":
            _attempts, _delay = _note_gateway_403(
                client, now=now, reregister_interval=_rr_iv, error_text=_last_text)
            _state["gateway_403_attempts"] = _attempts
            _state["gateway_403_backoff"] = _delay
    if _rr is not None:
        _reset_gateway_403_retry(client)
        _clear_credential_terminal()
        runtime_ids, engine_by_rid, _installed = _rr
        _state.update({"runtime_ids": runtime_ids, "engine_by_rid": engine_by_rid,
                       "installed": _installed})
        _partial = _register_partial_ids(client)
        _state["partial_invalid_ids"] = _partial
        if _partial:
            log.warning(f"register reply carried {len(_partial)} invalid runtime id(s) {_partial}; "
                        f"kept valid ids {runtime_ids}, re-registering in "
                        f"{min(_rr_iv, _PARTIAL_ID_REREGISTER_BACKOFF):.0f}s to backfill them")
        _probe = probe_fn or _probe_after_reregister
        _probe(installed, _installed)
    else:
        _state["ok"] = False
    _state["last_reregister"] = now
    _state["last_fast_scan"] = now
    if _state.get("gateway_403_backoff") is not None:
        _state["last_reregister"] = now - _rr_iv + float(_state["gateway_403_backoff"])
    if _state.get("partial_invalid_ids"):
        _state["last_reregister"] = now - _rr_iv + min(_rr_iv, _PARTIAL_ID_REREGISTER_BACKOFF)
    from src.kernel.otel import annotate_current_span as _annotate_span
    _annotate_span(ok=bool(_state.get("ok")),
                   runtime_ids=_state.get("runtime_ids"),
                   partial_invalid_ids=_state.get("partial_invalid_ids"))
    return _state


def tags_probe_reporter_for(reporters: dict, rid, *, scene: str = "", make=None):
    rep = reporters.get(rid)
    if rep is None:
        if make is not None:
            rep = make()
        else:
            from src.domains.runtime.engine.runtime_id_guard import ProbeFailureReporter
            rep = ProbeFailureReporter(scene=scene)
        if getattr(rep, "rid", None) is None:
            rep.rid = rid
        reporters[rid] = rep
    return rep


def prune_tags_probe_reporters(reporters: dict, live_ids) -> list:
    live = {str(x) for x in (live_ids or [])}
    dropped = [rid for rid in list(reporters) if str(rid) not in live]
    for rid in dropped:
        reporters.pop(rid, None)
    return dropped


def _handle_tags_probe_result(reporter, rid, reason: str, engine_name: str = "") -> bool:
    if not reason:
        reporter.observe("")
        return False
    due = reporter.observe(reason)
    if reporter.consecutive == 1 or due:
        if reason == "id_missing":
            log.error(f"{RUNTIME_ID_MISSING} rid={rid} engine={engine_name or '-'}: no valid "
                      f"runtime id — tag probe/claim skipped (no HTTP), forcing re-register")
        elif reason == "no_tags":
            log.warning(f"runtime tags probe: rid={rid} engine={engine_name or '-'} registered "
                        f"but has no tags (empty role_tags/scene_tags → dispatch has no basis)")
        elif reason == "unauthorized":
            log.error(f"runtime tags probe unauthorized: rid={rid} engine={engine_name or '-'} "
                      f"(401 on probe = config/ownership mismatch, not credential revocation)")
        elif reason == "not_found":
            log.warning(f"runtime tags probe not_found: rid={rid} (runtime row deleted or in "
                        f"re-derive window)")
        else:
            if due:
                log.warning(f"runtime tags probe rid={rid} engine={engine_name or '-'} kept "
                            f"failing with non-contract reason={reason} "
                            f"(counted as '{reporter.last_reason}', "
                            f"{reporter.consecutive} in a row)")
    if due:
        log.error(f"runtime tags probe failed {reporter.consecutive} times in a row "
                  f"(rid={rid} engine={engine_name or '-'} reason={reason} host={reporter.host}) "
                  f"— failure signal reported to master")
    return reason == "id_missing"


def _worker_probe_once(deadline=None):
    try:
        from src.domains.runtime.engine.engine_exclude import filter_excluded
        engines = filter_excluded(_discover_local_runtimes(), entry="worker_probe_once")
        for eng in engines:
            if not eng.get("installed"):
                _skip = {"status": "skip", "latency": 0,
                         "last_probe": _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z",
                         "error": "not installed"}
                _attach_backend_capability(_skip, eng["name"])
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = _skip
                continue
            _remaining = _probe_remaining(deadline)
            if _remaining is not None and _remaining <= 0:
                _budget_fail = {"status": "fail", "latency": 0,
                                "last_probe": _datetime.datetime.now(
                                    _datetime.timezone.utc).isoformat() + "Z",
                                "budget": 0.0,
                                "configured_budget": _probe_dispatch.probe_timeout_budget(
                                    eng["name"]),
                                "reason": _probe_dispatch._PROBE_FAIL_BUDGET,
                                "error": "probe budget exhausted before this engine was probed"}
                log.warning(f"worker engine probe: {eng['name']} -> fail (probe budget exhausted)")
                _attach_backend_capability(_budget_fail, eng["name"])
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = _budget_fail
                continue
            log.info(f"worker engine probe: testing {eng['name']}...")
            if deadline is None:
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""))
            else:
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""),
                                              deadline=deadline)
            _attach_backend_capability(result, eng["name"])
            result["last_probe"] = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
            with _worker_probe_lock:
                _worker_probe_results[eng["name"]] = result
            log.info(f"worker engine probe: {eng['name']} -> {result['status']} ({result['latency']}s)")
    except Exception as e:
        log.warning(f"worker engine probe (initial) error: {e}")


def _probe_after_registration(installed, deadline=None) -> list:
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    installed = filter_excluded(installed, entry="worker_after_registration")
    try:
        if deadline is None:
            _worker_probe_once()
        else:
            _worker_probe_once(deadline=deadline)
    except Exception as e:
        log.warning(f"worker probe after registration failed: {e}")
    try:
        _not_ok = [r for r in (installed or []) if r.get("installed")
                   and (_worker_probe_results.get(r.get("name")) or {}).get("status") != "ok"]
        if _not_ok:
            _start_first_probe_window(_not_ok, reason="startup")
            return _not_ok
    except Exception as _pfw:
        log.warning(f"worker first-probe window (startup) failed to start: {_pfw}")
    return []


_PROBE_BUDGET_GRACE = float(os.environ.get("RUNTIME_PROBE_BUDGET_GRACE", "10"))


def _iso_epoch_seconds(value) -> float | None:
    _txt = str(value or "").strip()
    if not _txt:
        return None
    if _txt.endswith("Z"):
        _txt = _txt[:-1]
    try:
        _dt = _datetime.datetime.fromisoformat(_txt)
    except ValueError:
        return None
    if _dt.tzinfo is None:
        _dt = _dt.replace(tzinfo=_datetime.timezone.utc)
    return _dt.timestamp()


def _mark_unprobed_engines_failed(installed, round_started_iso: str) -> None:
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    _now = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
    _round_epoch = _iso_epoch_seconds(round_started_iso)
    for eng in filter_excluded(installed, entry="worker_unprobed"):
        if not eng.get("installed"):
            continue
        _name = eng.get("name")
        with _worker_probe_lock:
            _cur = _worker_probe_results.get(_name)
            _cur_epoch = _iso_epoch_seconds((_cur or {}).get("last_probe"))
            _fresh = (_cur_epoch is not None and _round_epoch is not None
                      and _cur_epoch >= _round_epoch)
            if _fresh:
                continue
            _result = {"status": "fail", "latency": 0, "last_probe": _now,
                       "budget": 0.0,
                       "configured_budget": _probe_dispatch.probe_timeout_budget(_name),
                       "reason": _probe_dispatch._PROBE_FAIL_BUDGET,
                       "error": "probe budget exhausted before this engine was probed"}
            _worker_probe_results[_name] = _result
        log.warning(f"worker engine probe: {_name} -> fail (probe budget exhausted, "
                    f"registration continues)")


async def _run_registration_probe(installed, budget: float | None = None) -> None:
    _budget = _probe_dispatch.probe_total_budget() if budget is None else float(budget)
    _round_started = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
    _deadline = _time_mod.monotonic() + _budget
    _touch_liveness_heartbeat()
    _probe_task = asyncio.create_task(
        asyncio.to_thread(_probe_after_registration, installed, _deadline))
    try:
        _done, _pending = await asyncio.wait(
            {_probe_task}, timeout=_budget + _PROBE_BUDGET_GRACE)
    except asyncio.CancelledError:
        _probe_task.cancel()
        raise
    if not _done:
        log.warning(f"worker engine probe exceeded total budget {_budget:.0f}s "
                    f"(+{_PROBE_BUDGET_GRACE:.0f}s grace) — continuing to main loop; "
                    f"unprobed engines marked fail")
        _mark_unprobed_engines_failed(installed, _round_started)
        _probe_task.cancel()


def _worker_probe_loop():
    global _worker_probe_started
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    while True:
        _time_mod.sleep(_PROBE_INTERVAL)
        try:
            engines = filter_excluded(_discover_local_runtimes(), entry="worker_probe_loop")
            for eng in engines:
                if not eng.get("installed"):
                    _skip = {"status": "skip", "latency": 0,
                             "last_probe": _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z",
                             "error": "not installed"}
                    _attach_backend_capability(_skip, eng["name"])
                    with _worker_probe_lock:
                        _worker_probe_results[eng["name"]] = _skip
                    continue
                log.info(f"worker engine probe: testing {eng['name']}...")
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""))
                _attach_backend_capability(result, eng["name"])
                result["last_probe"] = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = result
                log.info(f"worker engine probe: {eng['name']} -> {result['status']} ({result['latency']}s)")
        except Exception as e:
            log.warning(f"worker engine probe loop error: {e}")


def _start_worker_probe():
    global _worker_probe_thread, _worker_probe_started
    if _worker_probe_started:
        return
    _worker_probe_started = True
    _worker_probe_thread = _threading.Thread(target=_worker_probe_loop, daemon=True, name="worker-engine-probe")
    _worker_probe_thread.start()
    log.info("Worker engine probe thread started (10min interval)")


def _collect_worker_probe_results() -> dict:
    with _worker_probe_lock:
        snapshot = dict(_worker_probe_results)
        return {
            eng: data for eng, data in snapshot.items()
            if data.get("last_probe") != _last_sent_probe_fingerprint.get(eng)
        }


def _mark_probe_fingerprint_sent(sent: dict) -> None:
    with _worker_probe_lock:
        for eng, data in (sent or {}).items():
            lp = (data or {}).get("last_probe") if isinstance(data, dict) else None
            if lp:
                _last_sent_probe_fingerprint[eng] = lp


def _merge_state_db_and_probe_metrics(metrics: dict) -> None:
    try:
        from src.domains.runtime.engine.state_db_maintenance import worker_metrics_snapshot
        metrics.update(worker_metrics_snapshot())
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.backend_health import probe_failure_metrics_snapshot
        metrics.update(probe_failure_metrics_snapshot())
    except Exception:
        pass
    try:
        from src.kernel import policy_metrics as _policy_metrics
        metrics.update(_policy_metrics.heartbeat_snapshot())
    except Exception as _pm_e:
        log.debug("policy metrics heartbeat snapshot skipped: %s", type(_pm_e).__name__)


def _derive_max_concurrent() -> int:
    from src.domains.runtime.engine.concurrency import resolve_max_concurrent
    return resolve_max_concurrent()


def _shard_max_concurrent(per_engine_quota: int, engine_count: int) -> int:
    from src.domains.runtime.engine.concurrency import shard_max_concurrent
    return shard_max_concurrent(per_engine_quota, engine_count)


def _reap_defunct_children() -> int:
    from src.domains.runtime.engine.child_process_ownership import reap_orphan_zombies
    reaped = reap_orphan_zombies()
    if reaped:
        log.info(f"defunct reap: {reaped} orphan child process(es) reaped")
    return reaped


def _collect_worker_metrics() -> dict:
    from src.domains.runtime.engine.os_adapter import is_windows, temp_dir as _os_temp
    metrics = {"cpu_percent": 0.0, "memory_percent": 0.0, "disk_percent": 0.0, "tmp_percent": 0.0, "bandwidth_percent": 0.0, "bandwidth_mbps": 0.0, "load_avg": "", "spec": "", "mem_available_mb": None}

    if is_windows():
        if not hasattr(_collect_worker_metrics, "_spec"):
            try:
                _cpu_count = os.cpu_count() or 1
                import subprocess as _ws
                _r = _ws.run(["wmic", "ComputerSystem", "get", "TotalPhysicalMemory"],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
                _mem_bytes = 0
                for _line in (_r.stdout or "").split("\n"):
                    _line = _line.strip()
                    if _line.isdigit():
                        _mem_bytes = int(_line)
                        break
                if _mem_bytes > 0:
                    _mem_gb = _mem_bytes // (1024**3)
                    _mem_label = f"{_mem_gb}G" if _mem_gb >= 1 else f"{_mem_bytes // (1024**2)}MB"
                else:
                    _mem_label = "?"
                _collect_worker_metrics._spec = f"{_cpu_count}C{_mem_label}"
            except Exception:
                _collect_worker_metrics._spec = ""
        metrics["spec"] = _collect_worker_metrics._spec

        try:
            import subprocess as _ws
            _r = _ws.run(["wmic", "CPU", "get", "LoadPercentage"],
                         capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
            for _line in (_r.stdout or "").split("\n"):
                _line = _line.strip()
                if _line.isdigit():
                    metrics["cpu_percent"] = float(_line)
                    break
        except Exception:
            pass

        try:
            import subprocess as _ws
            _r = _ws.run(["wmic", "OS", "get", "FreePhysicalMemory,TotalVisibleMemorySize"],
                         capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
            _vals = []
            for _line in (_r.stdout or "").split("\n"):
                _parts = _line.split()
                if len(_parts) == 2 and all(p.isdigit() for p in _parts):
                    _vals = [int(p) for p in _parts]
                    break
            if len(_vals) == 2 and _vals[1] > 0:
                metrics["memory_percent"] = round((_vals[1] - _vals[0]) / _vals[1] * 100, 1)
                metrics["mem_available_mb"] = _vals[0] // 1024
        except Exception:
            pass

        try:
            du = _shutil.disk_usage("C:\\")
            if du.total > 0:
                metrics["disk_percent"] = round(du.used / du.total * 100, 1)
        except Exception:
            pass

        try:
            _tmp = _os_temp()
            tu = _shutil.disk_usage(_tmp)
            if tu.total > 0:
                metrics["tmp_percent"] = round(tu.used / tu.total * 100, 1)
        except Exception:
            pass

        _windows_metrics_fallback(metrics)

        _merge_state_db_and_probe_metrics(metrics)
        try:
            from src.kernel import policy_metrics as _policy_metrics
            metrics.update(_policy_metrics.heartbeat_snapshot())
        except Exception as _pm_e:
            log.debug("policy metrics heartbeat snapshot skipped (windows): %s", type(_pm_e).__name__)
        try:
            metrics.update(disk_capacity_snapshot())
        except Exception:
            pass
        return metrics

    if not hasattr(_collect_worker_metrics, "_spec"):
        try:
            _cpu_count = os.cpu_count() or 1
            _mem_kb = 0
            with open("/proc/meminfo") as f:
                for _line in f:
                    if _line.startswith("MemTotal:"):
                        _mem_kb = int(_line.split()[1])
                        break
            if _mem_kb > 0:
                _mem_gb = _mem_kb * 1024 // (1024**3)
                _mem_label = f"{_mem_gb}G" if _mem_gb >= 1 else f"{_mem_kb // 1024}MB"
            else:
                _mem_label = "?"
            _collect_worker_metrics._spec = f"{_cpu_count}C{_mem_label}"
        except Exception:
            _collect_worker_metrics._spec = ""
    metrics["spec"] = _collect_worker_metrics._spec

    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()[1:]
        total = sum(int(x) for x in parts)
        idle = int(parts[3])
        if hasattr(_collect_worker_metrics, "_prev"):
            pt, pi = _collect_worker_metrics._prev
            dt = total - pt
            di = idle - pi
            if dt > 0:
                metrics["cpu_percent"] = round((1 - di / dt) * 100, 1)
        _collect_worker_metrics._prev = (total, idle)
    except Exception:
        pass

    try:
        mi = {}
        with open("/proc/meminfo") as f:
            for line in f:
                p = line.split(":")
                if len(p) == 2:
                    mi[p[0]] = int(p[1].strip().split()[0]) * 1024
        total_mem = mi.get("MemTotal", 0)
        if total_mem > 0:
            free = mi.get("MemFree", 0)
            buffers = mi.get("Buffers", 0)
            cached = mi.get("Cached", 0)
            sreclaimable = mi.get("SReclaimable", 0)
            used = total_mem - free - buffers - cached - sreclaimable
            metrics["memory_percent"] = round(used / total_mem * 100, 1)
            if "MemAvailable" in mi:
                metrics["mem_available_mb"] = mi["MemAvailable"] // (1024 * 1024)
    except Exception:
        pass

    try:
        du = _shutil.disk_usage("/")
        if du.total > 0:
            metrics["disk_percent"] = round(du.used / du.total * 100, 1)
    except Exception:
        pass

    try:
        tu = _shutil.disk_usage("/tmp")
        if tu.total > 0:
            metrics["tmp_percent"] = round(tu.used / tu.total * 100, 1)
    except Exception:
        pass

    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
            metrics["load_avg"] = ",".join(parts[:3])
    except Exception:
        pass

    try:
        _now_bw = time.time()
        _rx = _tx = 0
        with open("/proc/net/dev") as f:
            for _line in f:
                if ":" not in _line:
                    continue
                _name, _rest = _line.split(":", 1)
                _name = _name.strip()
                if _name == "lo":
                    continue
                _f = _rest.split()
                if len(_f) >= 9:
                    _rx += int(_f[0])
                    _tx += int(_f[8])
        _bw_prev = getattr(_collect_worker_metrics, "_bw_prev", None)
        if _bw_prev:
            _pts, _pbytes = _bw_prev
            _dt = _now_bw - _pts
            _db = (_rx + _tx) - _pbytes
            if _dt > 0 and _db >= 0:
                _mbps = _db * 8 / _dt / 1e6
                metrics["bandwidth_mbps"] = round(_mbps, 1)
                _thr = float(os.environ.get("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "10"))
                if _thr > 0:
                    metrics["bandwidth_percent"] = round(min(_mbps / _thr * 100, 100.0), 1)
        _collect_worker_metrics._bw_prev = (_now_bw, _rx + _tx)
    except Exception:
        pass

    _merge_state_db_and_probe_metrics(metrics)
    if not metrics.get("memory_percent") or not metrics.get("disk_percent"):
        _unix_metrics_psutil_fill(metrics)

    try:
        metrics.update(disk_capacity_snapshot())
    except Exception:
        pass

    return metrics


import logging as _logging_mod
_worker_log_buffer = _collections.deque(maxlen=50)
_worker_log_lock = _threading.Lock()

class _WorkerLogHandler(_logging_mod.Handler):
    def emit(self, record):
        try:
            if record.levelno >= _logging_mod.WARNING:
                with _worker_log_lock:
                    _worker_log_buffer.append({
                        "ts": _time_mod.strftime("%Y-%m-%d %H:%M:%S", _time_mod.localtime(record.created)),
                        "level": record.levelname,
                        "message": self.format(record)[:500],
                        "task_id": str(getattr(record, "task_id", "") or ""),
                        "runtime_id": int(getattr(record, "runtime_id", 0) or 0),
                    })
        except Exception:
            pass

try:
    _h = _WorkerLogHandler()
    _h.setLevel(_logging_mod.WARNING)
    log.addHandler(_h)
except Exception:
    pass


def _collect_recent_logs():
    with _worker_log_lock:
        if not _worker_log_buffer:
            return []
        return list(_worker_log_buffer)[-20:]


def _ack_sent_logs(sent):
    if not sent:
        return
    sent_ids = {id(ll) for ll in sent}
    with _worker_log_lock:
        remaining = list(_worker_log_buffer)
        _worker_log_buffer.clear()
        for ll in remaining:
            if id(ll) in sent_ids:
                sent_ids.discard(id(ll))
                continue
            _worker_log_buffer.append(ll)


def _heartbeat_logs_accepted(ok):
    if not isinstance(ok, dict) or ok.get("status") != "ok":
        return False
    state = ok.get("log_ingest")
    if isinstance(state, dict):
        return bool(state.get("ok"))
    return True

_OBS_SUPPORT = False
_OBS_FALLBACK = False
_OBS_FAIL_STREAK = 0
_OBS_OK_STREAK = 0
_OBS_FALLBACK_THRESHOLD = int(os.environ.get("RUNTIME_OBS_FALLBACK_THRESHOLD", "3"))


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return float(default)


def _workspace_patrol_interval() -> float:
    return max(_env_float("GRAPE_WORKSPACE_PATROL_INTERVAL", 3600.0), 60.0)


async def _run_workspace_patrol(active_cwds, label: str = "dispatch") -> None:
    """先清扫巡检基线下的逃逸进程，再回收工作副本。"""
    cwds = set(active_cwds or ())
    try:
        await asyncio.to_thread(_kill_workspace_stray_processes, cwds)
    except Exception as e:
        log.warning(f"workspace {label} stray-process sweep failed: {e}")
    try:
        from src.domains.runtime.engine import repogit
        await asyncio.to_thread(repogit.patrol_workspaces, cwds)
    except Exception as e:
        log.warning(f"workspace {label} patrol failed: {e}")


def _stray_live_engine_pids() -> set:
    try:
        from src.domains.runtime.agents.executor import active_proc_pids
        return set(active_proc_pids())
    except Exception:
        return set()


def _stray_proc_identity(pid):
    from src.domains.runtime.engine.os_adapter import _proc_start_ticks, proc_stat_info
    info = proc_stat_info(pid)
    if info is None:
        return None
    _pid, ppid, _pgrp, sess = info
    start = _proc_start_ticks(pid)
    if start is None:
        return None
    return ppid, sess, start


def _stray_cwd_norm(pid):
    from src.domains.runtime.engine.os_adapter import proc_cwd
    cwd = proc_cwd(pid)
    if not cwd:
        return None
    if cwd.endswith(" (deleted)"):
        cwd = cwd[:-len(" (deleted)")]
    return os.path.realpath(cwd)


def _stray_owned_cwd(path: str, base: str) -> bool:
    return path == base or path.startswith(base + os.sep)


def _stray_under_active(path: str, active) -> bool:
    return any(path == a or path.startswith(a + os.sep) for a in active)


def _stray_same_uid(pid: int, uid) -> bool:
    if uid is None:
        return True
    try:
        return os.stat(f"/proc/{pid}").st_uid == uid
    except OSError:
        return False


def _stray_sweep_round(base: str, active, live_engines, me: int,
                       my_session: int, uid) -> int:
    import signal
    from src.domains.runtime.engine.os_adapter import iter_proc_pids, proc_alive
    snapshot = set(iter_proc_pids())
    candidates = []
    for pid in snapshot:
        if pid == me or pid in live_engines or not _stray_same_uid(pid, uid):
            continue
        info = _stray_proc_identity(pid)
        if info is None:
            continue
        ppid, sess, start = info
        if sess == my_session or not (ppid == 1 or ppid == me or ppid not in snapshot):
            continue
        if not proc_alive(pid):
            continue
        path = _stray_cwd_norm(pid)
        if not path or not _stray_owned_cwd(path, base) or _stray_under_active(path, active):
            continue
        candidates.append((pid, ppid, sess, start, path))
    killed = 0
    for pid, ppid, sess, start, path in candidates:
        engines = _stray_live_engine_pids()
        if pid in engines or _stray_proc_identity(pid) != (ppid, sess, start):
            continue
        if not _stray_same_uid(pid, uid) or not proc_alive(pid):
            continue
        if _stray_cwd_norm(pid) != path or _stray_under_active(path, active):
            continue
        if not (ppid == 1 or ppid == me or ppid not in set(iter_proc_pids())):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
            log.info(f"workspace stray process killed pid={pid} cwd={path}")
        except ProcessLookupError:
            pass
        except Exception as e:
            log.debug(f"workspace stray sweep skip pid={pid}: {e}")
    return killed


def _kill_workspace_stray_processes(active_dirs=None, base_dir=None) -> int:
    """按 cwd 前缀清理巡检基线下的逃逸进程，仅命中无人接管的孤儿且避开活跃任务。"""
    from src.domains.runtime.engine.os_adapter import is_windows
    if is_windows() or not os.path.isdir("/proc") or not hasattr(os, "killpg"):
        return 0
    from src.kernel.config import WORKSPACE_DIR
    raw_base = base_dir or WORKSPACE_DIR or ""
    if not raw_base:
        return 0
    base = os.path.realpath(os.path.abspath(raw_base))
    active = [os.path.realpath(os.path.abspath(a))
              for a in (active_dirs or []) if a]
    try:
        from src.domains.runtime.agents.executor import _marker_active_cwds
        active.extend(os.path.realpath(c) for c in _marker_active_cwds() if c)
    except Exception:
        pass
    live_engines = _stray_live_engine_pids()
    me = os.getpid()
    try:
        my_session = os.getsid(0)
    except Exception:
        return 0
    uid = os.getuid() if hasattr(os, "getuid") else None
    total = _stray_sweep_round(base, active, live_engines, me, my_session, uid)
    if total:
        time.sleep(0.2)
        total += _stray_sweep_round(base, active, live_engines, me, my_session, uid)
    if total:
        log.info(f"workspace stray-process sweep killed {total} orphan(s) under {base}")
    return total


async def _patrol_workspaces_startup() -> None:
    await _run_workspace_patrol(set(), label="startup")


async def _patrol_workspaces_active(active_task_objs) -> None:
    cwds = {t.get("cwd") or "" for t in (active_task_objs or {}).values()}
    await _run_workspace_patrol(cwds, label="dispatch")


def _watchdog_timeout_for(env: dict | None = None) -> float:
    _src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
    try:
        return float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        return 3600.0


def _progress_age_for_task(task_id: str):
    try:
        from src.domains.runtime.engine.checkpoint import checkpoint_progress_age
        return checkpoint_progress_age(task_id)
    except Exception:
        return None


def _effective_progress_age_for_task(task_id: str):
    try:
        from src.domains.runtime.engine.checkpoint import (
            last_effective_progress_age,
        )
        return last_effective_progress_age(task_id)
    except Exception:
        return None


class _TaskTimeoutError(asyncio.TimeoutError):
    def __init__(self, reason: str, timeout_snapshot: dict | None = None):
        super().__init__(reason)
        self.timeout_snapshot = dict(timeout_snapshot or {})


async def _await_exec_with_progress(coro, *, task_id: str, task_timeout: float,
                                    policy: dict,
                                    progress_age_provider=None,
                                    effective_progress_age_provider=None):
    loop = asyncio.get_running_loop()
    _raw_budget = policy.get("total_budget")
    if _raw_budget is None:
        total_budget = float(task_timeout)
    else:
        try:
            total_budget = float(_raw_budget)
        except (TypeError, ValueError):
            total_budget = float(task_timeout)
    _raw_silent = policy.get("silent_window")
    silent_window = 600.0 if _raw_silent is None else float(_raw_silent)
    _raw_poll = policy.get("progress_poll_interval")
    poll = 30.0 if _raw_poll is None else float(_raw_poll)
    if poll <= 0:
        poll = 30.0
    if progress_age_provider is None:
        def progress_age_provider():
            return _progress_age_for_task(task_id)
    if effective_progress_age_provider is None:
        def effective_progress_age_provider():
            return _effective_progress_age_for_task(task_id)

    from src.domains.runtime.engine.timeout_policy import (
        decide_timeout_action, resolve_renewal,
    )

    start = loop.time()
    last_progress = start
    exec_task = asyncio.ensure_future(coro)
    try:
        if total_budget <= 0:
            raise _TaskTimeoutError(
                "timeout_budget_exhausted",
                {"renewal_count": 0,
                 "renewal_cap": round(float(policy.get("renewal_cap")
                                           or task_timeout)),
                 "renewed_task_timeout": round(float(task_timeout)),
                 "elapsed_sec": 0.0})
        while True:
            now = loop.time()
            wait_until = min(now + poll, start + max(total_budget, 0.0))
            timeout = max(0.0, wait_until - now)
            done, _pending = await asyncio.wait({exec_task}, timeout=timeout)
            if exec_task in done:
                return exec_task.result()
            now = loop.time()
            elapsed = now - start
            try:
                age = progress_age_provider()
            except Exception:
                age = None
            if age is not None:
                last_progress = now - float(age)
            try:
                eff_age = effective_progress_age_provider()
            except Exception:
                eff_age = None
            last_effective_at = ""
            last_effective_elapsed = None
            if eff_age is not None:
                last_effective_elapsed = max(0.0, elapsed - float(eff_age))
                last_effective_at = (
                    _datetime.datetime.now(_datetime.timezone.utc)
                    - _datetime.timedelta(seconds=float(eff_age))
                ).isoformat()
            renewal = resolve_renewal(
                policy, last_progress_elapsed=last_effective_elapsed)
            snapshot = {
                "renewal_count": renewal["renewal_count"],
                "renewal_cap": round(renewal["renewal_cap"]),
                "renewed_task_timeout": round(renewal["renewed_task_timeout"]),
                "last_effective_progress_at": last_effective_at,
                "elapsed_sec": round(elapsed, 3),
            }
            silent_elapsed = now - last_progress
            progress_active = (age is not None
                               and float(age) <= silent_window)
            decision = decide_timeout_action(
                elapsed=elapsed,
                task_timeout=float(renewal["renewed_task_timeout"]),
                total_budget=total_budget,
                silent_elapsed=silent_elapsed,
                silent_window=silent_window,
                progress_active=progress_active,
            )
            if decision.get("action") == "continue":
                continue
            raise _TaskTimeoutError(decision.get("reason") or "timeout", snapshot)
    finally:
        if not exec_task.done():
            exec_task.cancel()
            try:
                await exec_task
            except BaseException:
                pass


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return int(default)


def _validate_engine_model_registration(engine_name: str) -> dict:
    name = str(engine_name or "").strip().lower()
    try:
        from src.domains.runtime.engine.registry import validate_registration_model
        res = validate_registration_model(name)
    except Exception as e:
        log.warning(f"{name} model registration check failed: {e}")
        return {"engine": name, "status": "skipped", "message": f"check failed: {e}"}
    status = str(res.get("status") or "skipped")
    message = str(res.get("message") or "")
    if status == "misaligned":
        log.error(f"[model-check] {name} 拒绝健康注册（仅该引擎受影响）：{message}")
    elif status == "unreachable":
        log.warning(f"[model-check] {message}")
    elif status == "ok":
        log.info(f"[model-check] {message}")
    return {"engine": name, "status": status, "message": message}


def _model_gate_state_file_candidates() -> list[str]:
    name = "model_gate_failures"
    out: list[str] = []
    env_path = (os.environ.get("GRAPE_MODEL_GATE_STATE_FILE") or "").strip()
    if env_path:
        out.append(env_path)
    try:
        from src.domains.runtime.engine.os_adapter import config_dir
        out.append(os.path.join(config_dir(), name))
    except Exception:
        pass
    out.append(os.path.join(_own_install_dir(), "etc", name))
    out.append(os.path.join("/etc/grape", name))
    return out


def _model_gate_consecutive_failures() -> int:
    for path in _model_gate_state_file_candidates():
        try:
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as f:
                head = (f.readline() or "").split("\t")[0].strip()
            return max(0, int(head)) if head.isdigit() else 0
        except Exception:
            continue
    return 0


def _model_alignment_payload(status: str, message: str) -> dict:
    from datetime import datetime, timezone
    return {"status": str(status or "skipped"),
            "reason": str(message or "")[:255],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "consecutive_failures": _model_gate_consecutive_failures()}


def _discover_local_runtimes() -> list[dict]:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.worker.discover", {"entry": "worker_discover"}), \
            feature_profile({"feature": "runtime.engine", "operation": "worker_discover"}):
        return _discover_local_runtimes_impl()


def _discover_local_runtimes_impl() -> list[dict]:
    from src.domains.runtime.engine.registry import discover_runtimes
    from src.domains.runtime.agents.executor import local_discovery_bypass
    from src.domains.runtime.engine.acp_bootstrap import _ensure_hermes_acp
    from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_max_concurrent
    from src.domains.runtime.engine.engine_exclude import filter_excluded
    out = []
    with local_discovery_bypass():
        rows = discover_runtimes() or []
    for r in filter_excluded(rows, entry="worker_discover"):
        version = ""
        healthy = False
        cli = r.get("cli_path") or ""
        if cli:
            try:
                import subprocess
                res = subprocess.run([cli, "--version"], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20,
                                     env=strip_keyring_local_admin_env())
                healthy = res.returncode == 0
                if healthy:
                    version = (res.stdout or "").strip().split("\n")[0][:60]
            except Exception:
                pass
        if healthy and (r["name"] or "").lower() == "hermes":
            healthy = _ensure_hermes_acp(cli)
        _model_alignment = None
        _engine_lname = (r["name"] or "").strip().lower()
        if healthy and (_engine_lname.startswith("opencode") or _engine_lname == "hermes"):
            _engine_key = "opencode" if _engine_lname.startswith("opencode") else "hermes"
            _reg_res = _validate_engine_model_registration(_engine_key)
            _reg_status = str(_reg_res.get("status") or "")
            _reg_msg = str(_reg_res.get("message") or "")
            if _reg_status == "misaligned":
                healthy = False
            _model_alignment = _model_alignment_payload(_reg_status, _reg_msg)
        _healthy_without_provider = healthy
        _llm_state = None
        try:
            from src.domains.runtime.engine.provider_check import (
                resolve_runtime_type, validate_engine_llm_provider,
            )
            _runtime_type = resolve_runtime_type(r.get("runtime_type"))
            _llm_state = validate_engine_llm_provider(r["name"], runtime_type=_runtime_type)
            if not _llm_state.get("ok"):
                healthy = False
                _provider_check_log_failure(r["name"], _llm_state)
            else:
                _provider_check_log_available(r["name"], _llm_state)
        except Exception as _pe:
            log.warning(f"[provider-check] {r.get('name')} validation skipped: {_pe}")
            _llm_state = None
        from src.domains.runtime.engine.instances import engine_display_name, ENGINE_DISPLAY_NAMES
        _et = (r["name"] or "").strip().lower()
        _dn = ENGINE_DISPLAY_NAMES.get(_et, "")
        try:
            from src.domains.runtime.engine.backend_capability import probe_engine_capability
            _cap = probe_engine_capability(r["name"], cli)
        except Exception as _ce:
            _cap = {"status": "unknown", "reason": f"probe failed: {_ce}",
                    "engine": r["name"], "command": "", "executable": ""}
        _model = ""
        try:
            from src.domains.runtime.engine.engine_model import detect_engine_model
            _model = detect_engine_model(r["name"])
        except Exception as _e:
            _logging_mod.getLogger("engine.agent").debug(
                "model detect failed for %s: %s", r["name"], _e)
            _model = ""
        _engine_mc = _resolve_max_concurrent()
        out.append({"name": r["name"], "display_name": (_dn.capitalize() if _dn else r["name"]),
                    "version": version, "healthy": healthy, "cli_path": cli,
                    "healthy_without_provider": _healthy_without_provider,
                    "installed": r.get("installed", False), "backend_capability": _cap,
                    "llm_provider": _llm_state, "model_alignment": _model_alignment,
                    "model": _model, "max_concurrent": _engine_mc})
    return out


def _remap_cwd(path: str) -> str:
    if not path:
        return path
    from src.domains.runtime.engine.os_adapter import remap_cwd as _os_remap
    import os as _os
    mapping = _os.environ.get("RUNTIME_CWD_PREFIX_MAP", "")
    if not mapping:
        return _os_remap(path)
    for pair in mapping.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        src, dst = pair.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if src and path.startswith(src):
            return dst + path[len(src):]
    return path


def _backend_for_engine(engine_name: str | None = "") -> str:
    from src.domains.runtime.engine.instances import canonical_engine

    return canonical_engine(engine_name)


def _usage_retry_engine(engine_name: str | None) -> bool:
    from src.domains.runtime.engine.instances import usage_retry_engine

    return usage_retry_engine(engine_name)


def _usage_mode_of(engine_name: str | None) -> str:
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().usage_mode(engine_name)
    except Exception:
        return ""


def backend_for_engine(engine_name: str | None = "") -> str:
    name = (engine_name or "").lower()
    from src.domains.runtime.agents.executor import _BACKENDS
    for backend_name in sorted(_BACKENDS, key=len, reverse=True):
        if name.startswith(backend_name):
            return backend_name
    log.error(f"backend_for_engine: no match for '{engine_name}', registered={list(_BACKENDS.keys())}")
    return ""


def _scan_local_skills() -> list[dict]:
    import os as _os
    from src.domains.runtime.engine.os_adapter import (
        engine_skill_dirs, extra_skill_dirs, engine_skill_dir_keys,
    )

    # per-engine 专属 skill 目录（跨平台）——键由 os_adapter 统一登记表提供，
    # 台账与详扫共用同一份键，禁止再内嵌手写副本（副本表曾漏 aishell-dsh，
    # 见 Issue #6243 REQ-D14）。
    engine_dirs = {k: engine_skill_dirs(k) for k in engine_skill_dir_keys()}

    extra_dirs = extra_skill_dirs()

    def _scan_dir(base_dir: str) -> list[str]:
        skills = []
        if not _os.path.isdir(base_dir):
            return skills
        try:
            for entry in _os.listdir(base_dir):
                entry_path = _os.path.join(base_dir, entry)
                if not _os.path.isdir(entry_path):
                    continue
                if _os.path.isfile(_os.path.join(entry_path, "SKILL.md")):
                    skills.append(entry)
                else:
                    try:
                        for sub in _os.listdir(entry_path):
                            sub_path = _os.path.join(entry_path, sub)
                            if _os.path.isdir(sub_path) and _os.path.isfile(_os.path.join(sub_path, "SKILL.md")):
                                skills.append(sub)
                    except Exception:
                        pass
        except Exception:
            pass
        return skills

    common_skills: set[str] = set()
    for d in extra_dirs:
        common_skills.update(_scan_dir(d))

    result = []
    for engine, dirs in engine_dirs.items():
        engine_skills: set[str] = set()
        for d in dirs:
            engine_skills.update(_scan_dir(d))
        engine_skills |= common_skills
        if engine_skills:
            result.append({"engine": engine, "skills": sorted(engine_skills)})

    return result


def _scan_local_skills_with_detail(engine_type: str) -> list[dict]:
    import os as _os

    all_skills = _scan_local_skills()
    engine_key = (engine_type or "").strip().lower()
    skill_names = []
    for entry in all_skills:
        if (entry.get("engine") or "").strip().lower() == engine_key:
            skill_names = entry.get("skills") or []
            break

    # 扫描根直接取 os_adapter.engine_skill_dirs 单一来源：详扫与 worker 台账
    # 同口径，不在此维护手写副本表（副本表曾漏 opencode 的 ~/.agents/skills
    # 与 aishell-dsh 整键，导致详扫解析不到实载技能，Issue #6243/#5235）。
    # 额外目录复用 os_adapter.extra_skill_dirs()（os.pathsep 跨平台分隔），
    # 禁止本地硬编码 ":"（Windows 会与 ";" 分叉）。
    from src.domains.runtime.engine.os_adapter import (
        engine_skill_dirs as _engine_skill_dirs,
        extra_skill_dirs as _extra_skill_dirs,
    )
    scan_dirs = list(_engine_skill_dirs(engine_key))
    scan_dirs.extend(_extra_skill_dirs())

    skill_details = []
    for sname in skill_names:
        detail = {"name": sname, "description": "", "path": "", "file_count": 0, "provider": engine_type}
        for base_dir in scan_dirs:
            p1 = _os.path.join(base_dir, sname)
            if _os.path.isfile(_os.path.join(p1, "SKILL.md")):
                detail["path"] = p1
                break
            if _os.path.isdir(base_dir):
                for cat in _os.listdir(base_dir):
                    p2 = _os.path.join(base_dir, cat, sname)
                    if _os.path.isfile(_os.path.join(p2, "SKILL.md")):
                        detail["path"] = p2
                        break
                if detail["path"]:
                    break
        if detail["path"]:
            try:
                with open(_os.path.join(detail["path"], "SKILL.md"), "r", encoding="utf-8") as f:
                    content = f.read()
                if content.startswith("---"):
                    end = content.find("---", 3)
                    if end > 0:
                        fm = content[3:end]
                        for line in fm.split("\n"):
                            if line.strip().startswith("description:"):
                                desc = line.split("description:", 1)[1].strip()
                                desc = desc.strip("\"'")
                                if desc:
                                    detail["description"] = desc[:200]
                                break
            except Exception:
                pass
            try:
                detail["file_count"] = sum(1 for _ in _os.walk(detail["path"]))
            except Exception:
                pass
        skill_details.append(detail)
    return skill_details


def _worker_server_url_reachable(rts: str, task_server_url: str) -> bool:
    if not rts or not task_server_url or rts.rstrip("/") == task_server_url.rstrip("/"):
        return False
    cache_key = (rts.rstrip("/"), task_server_url.rstrip("/"))
    now = _time_mod.time()
    with _worker_url_probe_lock:
        hit = _worker_url_probe_cache.get(cache_key)
        if hit and now - hit[0] < 60:
            return hit[1]
    ok = False
    try:
        probe_url = rts.rstrip("/") + "/api/runtime/runtimes/0/tags"
        r = _subprocess.run(
            ["curl", "-sS", "--connect-timeout", "1", "--max-time", "2",
             "-o", "/dev/null", "-w", "%{http_code}", probe_url],
            capture_output=True, timeout=3, text=True,
        )
        code = (r.stdout or "").strip()
        ok = r.returncode == 0 and code.isdigit() and 100 <= int(code) < 600
    except Exception:
        ok = False
    with _worker_url_probe_lock:
        _worker_url_probe_cache[cache_key] = (now, ok)
    return ok


def _same_url_host(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        from urllib.parse import urlsplit
        ua = urlsplit(a.strip())
        ub = urlsplit(b.strip())
        if (ua.scheme.lower(), ua.netloc.lower()) != (ub.scheme.lower(), ub.netloc.lower()):
            return False
        pa = (ua.path or "").rstrip("/")
        pb = (ub.path or "").rstrip("/")
        return pa == pb
    except Exception:
        return a.strip().lower().rstrip("/") == b.strip().lower().rstrip("/")


def _apply_local_worker_base_override(env: dict, task: dict, local_base: str):
    from src.kernel.prompt_builder import is_task_business_base_degraded as _is_degraded
    _business_base = env.get("GRAPE_SERVER_URL") or ""
    _runtime_base = task.get("server_url") or env.get("RUNTIME_SERVER_URL") or ""
    _degraded = _is_degraded(env)
    _loopback_business = ("127.0.0.1" in _business_base) or ("localhost" in _business_base)
    _single_address = (not _degraded) and (_loopback_business or (not _business_base)
                       or _same_url_host(_business_base, _runtime_base))
    env["RUNTIME_SERVER_URL"] = local_base
    task["server_url"] = local_base
    if _single_address:
        env["GRAPE_SERVER_URL"] = local_base
        log.info("local worker: single-address deploy, override GRAPE_SERVER_URL -> %s", local_base)
    _business_effective = env.get("GRAPE_SERVER_URL") or ""
    from src.kernel.service_diagnostics import (
        SERVICE_BASE_ENV_KEYS as _svc_keys,
        SERVICE_BASE_FOLLOW as _svc_follow,
    )
    _svc_refs = []
    for _svc, _key in _svc_keys.items():
        if _svc_follow.get(_svc) == "runtime":
            _ref, _target = _runtime_base, local_base
        else:
            _ref, _target = _business_base, _business_effective
        _svc_refs.append((_key, _svc, _ref, _target))
    _overridden = {}
    for _key, _svc, _ref, _target in _svc_refs:
        _val = env.get(_key) or ""
        if not _val or (_ref and _same_url_host(_val, _ref)):
            if _target and _target != _val:
                env[_key] = _target
                _overridden[_svc] = "local_worker_override"
    if _overridden:
        try:
            import json as _json_base_src
            _sources = _json_base_src.loads(env.get("GRAPE_BASE_URL_SOURCES") or "{}")
            _sources.update(_overridden)
            env["GRAPE_BASE_URL_SOURCES"] = _json_base_src.dumps(
                _sources, ensure_ascii=False, sort_keys=True)
        except Exception:
            pass
        log.info("local worker: override service base env -> %s (%s)",
                 local_base, ",".join(sorted(_overridden)))


def _current_username() -> "str | None":
    user = os.environ.get("USER", "")
    if user:
        return user
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        pass
    if hasattr(os, "getuid"):
        return str(os.getuid())
    return None


_task_term_causes: dict = {}


def record_task_term_cause(tid: str, cause: str, detail: str = ""):
    from src.domains.runtime.agents.failure_info import TERM_CAUSES
    if not tid or cause not in TERM_CAUSES:
        return
    _task_term_causes[tid] = {"cause": cause, "detail": str(detail or "")[:200]}


def take_task_term_cause(tid: str) -> dict | None:
    return _task_term_causes.pop(tid, None) if tid else None


def register_result_term_cause(tid: str, result) -> None:
    """done(exit<0) 上报前：执行结果机器字段转结构化 cause 登记（Issue #6094 F2）。

    云沙箱静默超时等终止点在 done dict 携带 ``term_cause`` 机器字段
    （TERM_CAUSES 之一）；此处转登记供 task_term_cause_report_prefix 优先消费，
    文案推断退为最后兜底。非 dict / 无字段 / 非法标签 / 非负退出码一律跳过；
    已有登记不覆盖（worker 侧终止点先到先得，如 watchdog 已登记 task_timeout）。
    """
    if not tid or not isinstance(result, dict):
        return
    try:
        _exit = int(result.get("exit_code"))
    except (TypeError, ValueError):
        return
    if _exit >= 0 or tid in _task_term_causes:
        return
    from src.domains.runtime.agents.failure_info import TERM_CAUSES
    _cause = str(result.get("term_cause") or "").strip()
    if _cause not in TERM_CAUSES:
        return
    _task_term_causes[tid] = {
        "cause": _cause,
        "detail": str(result.get("term_cause_detail") or "")[:200],
    }


_REPORT_TIMEOUT_STRONG_SIGNS = (
    "timed out after", "silent timeout", "task timeout", "任务超时")


def _infer_report_text_term_cause(exit_code, text: str = "") -> str:
    """上报文本的受限 cause 推断（Issue #6094 F2：文案仅最后兜底）。

    只认两类强证据：显式 ``cause=`` 标签（parse_term_cause 严格模式）与强超时
    签名（timed out after / silent timeout / task timeout / 任务超时）＋原有
    cancel/daemon 线索。弱 ``timeout`` 子串（connection timeout / 上游 RPC
    timeout 等无关文案）不再归 task_timeout，防误归因污染超时统计。无强证据
    返回空串（交 sandbox_evict 兜底）；非负 exit_code 一律空串。
    """
    try:
        _code = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if _code >= 0:
        return ""
    from src.domains.runtime.agents.failure_info import parse_term_cause
    _label = parse_term_cause(text)
    if _label:
        return _label
    low = str(text or "").lower()
    if any(k in low for k in _REPORT_TIMEOUT_STRONG_SIGNS):
        return "task_timeout"
    if "cancel" in low or "取消" in low or ("终止" in low and "人工" in low):
        return "user_cancel"
    if "daemon" in low or "shutdown" in low:
        return "daemon_shutdown"
    return ""


def task_term_cause_report_prefix(tid: str, exit_code, text: str = "",
                                  errors=None) -> str:
    """done(exit<0) 上报文本的 cause 前缀构造（取出即消费登记）。

    - 结构化登记优先（worker 侧终止点 record / 执行结果机器字段转登记）；
    - 无登记时文案推断仅作最后兜底并显式标注降级（且只认显式 cause= 标签与
      强超时签名，弱 timeout 子串不归因——Issue #6094 F2）；
    - 文本已携带 cause 标签 → 返回空串（不重复前缀）；
    - 非负退出码一律返回空串（信号归因只对负数退出码有意义）；
    - 无 text 时把 errors 头两条附进前缀（引擎侧归因一并上报，QA 验收：errors 可读）。
    """
    from src.domains.runtime.agents.failure_info import build_term_cause_text
    try:
        _exit = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if _exit >= 0:
        take_task_term_cause(tid)
        return ""
    _joined = " | ".join(
        str(t or "").strip() for t in [text] + [str(e or "") for e in (errors or [])][:2]
        if str(t or "").strip())
    if "cause=" in _joined:
        return ""
    rec = take_task_term_cause(tid) or {}
    cause = rec.get("cause")
    _from_text = False
    if not cause:
        # Issue #6094：无登记时才做文案推断（最后兜底）；无强证据 → dev 兜底 unknown_termination。
        cause = _infer_report_text_term_cause(_exit, _joined)
        _from_text = bool(cause)
        cause = cause or "unknown_termination"
    prefix = build_term_cause_text(cause, _exit)
    if rec.get("detail"):
        prefix += f" ({rec['detail']})"
    elif _from_text:
        prefix += " (inferred from error text)"
    _err_bits = [str(e or "").strip() for e in (errors or [])[:2] if str(e or "").strip()]
    if not str(text or "").strip() and _err_bits:
        prefix += " | " + "; ".join(_err_bits)
    return prefix


def apply_term_cause_to_report(tid: str, exit_code, text: str, errors=None) -> str:
    prefix = task_term_cause_report_prefix(tid, exit_code, text, errors)
    if not prefix:
        return text or ""
    _body = str(text or "").strip()
    return f"{prefix} | {_body}" if _body else prefix


SELF_REPORTED_ERROR_MARKER = "self_reported_error"


def self_reported_error_report_prefix(exit_code) -> str:
    try:
        _exit = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if _exit >= 0:
        return ""
    return f"{SELF_REPORTED_ERROR_MARKER}(cause={SELF_REPORTED_ERROR_MARKER}) exit_code={_exit}"


def apply_self_reported_error_to_report(tid: str, exit_code, text: str = "",
                                        errors=None) -> str:
    take_task_term_cause(tid)
    prefix = self_reported_error_report_prefix(exit_code)
    if not prefix:
        return text or ""
    _body = str(text or "").strip()
    if SELF_REPORTED_ERROR_MARKER in _body:
        return _body
    if not _body:
        _err_bits = [str(e or "").strip() for e in (errors or [])[:2]
                     if str(e or "").strip()]
        if _err_bits:
            _body = "; ".join(_err_bits)
    return f"{prefix} | {_body}" if _body else prefix


def _stale_engine_pids(task: dict, backend: str = "opencode") -> list[tuple[int, int | None]] | None:
    from src.domains.runtime.engine.os_adapter import probe_process_snapshots_by_cwd
    cwd = _remap_cwd(task.get("cwd") or "")
    if not cwd:
        log.warning(f"_stale_engine_pids({backend}) no cwd, skip this round")
        return None
    try:
        return list(probe_process_snapshots_by_cwd(backend, cwd))
    except Exception as e:
        log.warning(f"_stale_engine_pids({backend}) probe failed, skip this round: {e}")
        return None


def _kill_engine_pid(pid: int, cwd: str, backend: str = "opencode", *,
                     expected_start: int | None = None,
                     rescan_workspace: bool = True) -> bool:
    from src.domains.runtime.engine.os_adapter import (
        is_windows, terminate_process_tree, dir_within, proc_cwd, _proc_start_ticks,
        TERM_GRACE_SECONDS)
    if not is_windows():
        if expected_start is not None and _proc_start_ticks(pid) != expected_start:
            log.debug(f"skip pinned pid={pid}: start-ticks changed (pid reused)")
            return False
        proc_cwd_path = proc_cwd(pid)
        if not (proc_cwd_path and dir_within(proc_cwd_path, cwd)):
            log.debug(f"skip pinned pid={pid}: cwd mismatch")
            return False
    facts = terminate_process_tree(
        pid, workspace=cwd, rescan_workspace=rescan_workspace,
        grace_seconds=TERM_GRACE_SECONDS)
    if facts["killed"]:
        log.info(f"killed {backend} pid={pid} killed={facts['killed']} "
                 f"escaped={facts['escaped']} escalated={facts['escalated']}")
        return True
    return False


def _discover_stale_engine_pids(backend: str, cwd: str, patterns: list[str]) -> list[int]:
    from src.domains.runtime.engine.os_adapter import (
        is_windows, dir_within, proc_cwd)
    import subprocess
    pids: list[int] = []
    if is_windows():
        for pattern in patterns:
            try:
                out = subprocess.run(
                    ["wmic", "process", "where",
                     f"CommandLine like '%{pattern}%'",
                     "get", "ProcessId"],
                    capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5
                )
                for line in (out.stdout or "").strip().split("\n"):
                    line = line.strip()
                    if line.isdigit():
                        pids.append(int(line))
            except Exception as e:
                log.warning(f"_kill_stale_engine({backend}, pattern={pattern}) failed: {e}")
        return pids
    user = _current_username()
    for pattern in patterns:
        try:
            pgrep_args = ["pgrep", "-u", user, "-f", pattern] if user else ["pgrep", "-f", pattern]
            out = subprocess.run(
                pgrep_args,
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5
            )
            for pid_str in out.stdout.strip().split():
                if not pid_str:
                    continue
                try:
                    pid = int(pid_str)
                    proc_cwd_path = proc_cwd(pid)
                    if proc_cwd_path and dir_within(proc_cwd_path, cwd):
                        pids.append(pid)
                except Exception as e:
                    log.debug(f"skip pid={pid}: {e}")
        except Exception as e:
            log.warning(f"_kill_stale_engine({backend}, pattern={pattern}) failed: {e}")
    return pids


def _kill_stale_engine(task: dict, backend: str = "opencode",
                       pids: list[tuple[int, int | None]] | None = None):
    cwd = _remap_cwd(task.get("cwd") or os.getcwd())
    patterns = {
        "hermes": ["hermes acp", "hermes chat", "hermes -z"],
        "hwcloud": ["hwcloud serve --acp"],
        "codearts": ["codearts run"],
        "codex": ["codex exec"],
        "dsh": ["dsh headless"],
    }.get(backend, ["opencode run"])

    _snapshot = pids is not None
    if _snapshot:
        _targets = list(pids)
    else:
        _targets = [(pid, None) for pid in _discover_stale_engine_pids(backend, cwd, patterns)]
    killed_any = False
    for pid, expected_start in _targets:
        try:
            if _kill_engine_pid(pid, cwd, backend, expected_start=expected_start,
                                rescan_workspace=not _snapshot):
                killed_any = True
        except Exception as e:
            log.debug(f"skip pid={pid}: {e}")
    if not killed_any:
        log.info(f"_kill_stale_engine({backend}): no matching process found for cwd={cwd}")


_SWEEP_BG_LOCK = _threading_sweep.Lock()
_SWEEP_BG_STATE = {"running": False, "pending": {}, "last": 0.0}


def _env_sweep_interval(default: float = 2.0) -> float:
    raw = (os.environ.get("GRAPE_SWEEP_BG_INTERVAL_SEC") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


_SWEEP_BG_INTERVAL = _env_sweep_interval()


def _sweep_orphans_bg(workspace_root: str, label: str, active_cwds=None):
    """Issue #5048 B：后台 daemon 线程执行孤儿进程兜底回收。"""
    if not workspace_root:
        return
    import threading as _threading
    import time as _time

    lock = _SWEEP_BG_LOCK

    with lock:
        _SWEEP_BG_STATE["pending"][workspace_root] = (label, active_cwds)
        if _SWEEP_BG_STATE["running"]:
            return
        _SWEEP_BG_STATE["running"] = True

    def _worker():
        while True:
            with lock:
                batch = _SWEEP_BG_STATE["pending"]
                _SWEEP_BG_STATE["pending"] = {}
                if not batch:
                    _SWEEP_BG_STATE["running"] = False
                    return
            wait = _SWEEP_BG_INTERVAL - (_time.monotonic() - _SWEEP_BG_STATE["last"])
            if wait > 0:
                _time.sleep(wait)
            for root, (lbl, cwds) in batch.items():
                try:
                    from src.domains.runtime.agents.executor import sweep_orphan_processes
                    _counts = sweep_orphan_processes(root, cwds)
                    if any(_counts.values()):
                        log.info(f"sweep_orphan_processes[{lbl}]: {_counts} "
                                 f"(root={root})")
                except Exception as _e:
                    log.warning(f"sweep_orphan_processes[{lbl}] failed: {_e}")
            with lock:
                _SWEEP_BG_STATE["last"] = _time.monotonic()

    _threading.Thread(target=_worker, name="orphan-sweep-bg", daemon=True).start()


def _select_obs_ref_key(skill_files, skill: str) -> str:
    """引用单写格式按绑定技能名取 ``__obs_key__``（与 local_claimer 同源判定）。

    多技能载荷下不能取首个键：那会拉到非绑定技能的包，随后校验失败并被归为
    可重派（Issue #7463）。
    """
    from src.domains.runtime.engine.local_claimer import _obs_key_from_skill_files
    return _obs_key_from_skill_files(skill_files, skill)


def _fetch_skill_zip_by_key(obs_key: str, task_id: str = "") -> bytes | None:
    timeout = float(os.environ.get("RUNTIME_OBS_FETCH_TIMEOUT", "10"))
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    token = os.environ.get("RUNTIME_TOKEN", "")
    if task_id and token:
        try:
            req = _urllib.Request(
                f"{server}/api/runtime/tasks/{task_id}/skill-zip",
                data=b"",
                headers={"Authorization": f"Bearer {token}"},
                method="POST")
            with _urllib.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read())
            b64 = (payload or {}).get("zip_base64") or ""
            if b64:
                log.info(f"[skill] __obs_key__ 服务端代拉成功 task={task_id}")
                return _b64.b64decode(b64)
        except Exception as e:
            log.warning(f"[skill] __obs_key__ 代拉失败: {type(e).__name__}")
    log.warning(f"[skill] __obs_key__ 拉取通道不可用（无 task_id/token）key={obs_key[:60]}")
    return None


def _fetch_skill_zip(skill_obs_url: str, task_id: str = "") -> bytes | None:
    timeout = float(os.environ.get("RUNTIME_OBS_FETCH_TIMEOUT", "10"))
    retries = int(os.environ.get("RUNTIME_OBS_FETCH_RETRIES", "3"))
    for i in range(retries):
        try:
            with _urllib.urlopen(skill_obs_url, timeout=timeout) as resp:
                data = resp.read()
            if data:
                return data
            log.warning(f"[skill] OBS URL 直连返回空({i + 1}/{retries})")
        except Exception as e:
            log.warning(f"[skill] OBS URL 直连失败({i + 1}/{retries}): {type(e).__name__}")
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    token = os.environ.get("RUNTIME_TOKEN", "")
    if task_id and token:
        try:
            req = _urllib.Request(
                f"{server}/api/runtime/tasks/{task_id}/skill-zip",
                data=b"",
                headers={"Authorization": f"Bearer {token}"},
                method="POST")
            with _urllib.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read())
            b64 = (payload or {}).get("zip_base64") or ""
            if b64:
                log.info(f"[skill] 服务端代拉成功 task={task_id}")
                return _b64.b64decode(b64)
            log.warning(f"[skill] 代拉返回空 task={task_id}")
        except Exception as e:
            log.warning(f"[skill] 服务端代拉失败: {type(e).__name__}")
    return None


async def _stream_runtime_async(*args, _workspace=None, **kwargs):
    import queue as _queue
    from src.domains.runtime.engine.executor import stream_runtime
    q: _queue.Queue = _queue.Queue(maxsize=256)
    sentinel = object()
    closed = _threading.Event()

    def _put(evt):
        while not closed.is_set():
            try:
                q.put(evt, timeout=0.05)
                return True
            except _queue.Full:
                continue
        return False

    def _produce():
        _yielded = False
        try:
            for evt in stream_runtime(*args, **kwargs):
                _yielded = True
                if not _put(evt):
                    return
        except Exception as e:
            from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure as _is_sf
            from src.domains.runtime.agents.failure_info import (
                SESSION_START_SPAWN_FAILED, session_start_failure_entry)
            _prefix = "engine stream crashed" if _yielded else "engine start failed"
            _reason = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            log.error(f"stream_runtime producer error: {_prefix}: {_reason}")
            _msg = f"{_prefix}: {_reason}"
            _code = ""
            _diagnostics = []
            if not _yielded and (_is_sf(e) or isinstance(e, OSError)):
                _code = SESSION_START_SPAWN_FAILED
                _diagnostics = [session_start_failure_entry(_code, _msg)]
                _msg = _diagnostics[0]["message"]
            _put(("done", {
                "_error": _msg,
                "exit_code": -1,
                "text": "",
                "errors": [_msg],
                "_error_code": _code,
                "diagnostics": _diagnostics,
            }))
        finally:
            _put(sentinel)

    import threading
    _t = threading.Thread(target=_workspace.wrap(_produce) if _workspace else _produce, daemon=True)
    _t.start()
    try:
        while True:
            try:
                evt = q.get_nowait()
            except _queue.Empty:
                await asyncio.sleep(0.001)
                continue
            if evt is sentinel:
                break
            yield evt
    finally:
        closed.set()


async def _materialize_files(client, tid, files_dict, file_urls, dest_dir, tag="files"):
    import os as _os
    if not files_dict and not file_urls:
        return

    if not file_urls:
        for rel, content in (files_dict or {}).items():
            if rel == ".metadata.json":
                continue
            dest = _os.path.join(dest_dir, rel)
            _os.makedirs(_os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content)
        return

    stats = {"url_fail": 0, "storage_fail": 0, "empty": 0}
    need_storage = {}

    for rel, content in (files_dict or {}).items():
        if rel == ".metadata.json":
            continue
        meta = file_urls.get(rel, {})
        url = meta.get("url", "")
        got_content = None

        if url:
            try:
                def _download(_u=url):
                    with _urllib.urlopen(_u, timeout=10) as _resp:
                        return _resp.read()
                raw = await asyncio.to_thread(_download)
                got_content = raw.decode("utf-8") if isinstance(raw, bytes) else (raw or "")
                if not got_content:
                    raise ValueError("empty response")
            except Exception as e:
                log.warning(f"[{tag}] url download failed: rel={rel}, err={type(e).__name__}")
                stats["url_fail"] += 1
                got_content = None

        if got_content is None and content:
            got_content = content

        if got_content is None:
            storage_key = meta.get("storage_key", "")
            if storage_key:
                need_storage[storage_key] = rel
            else:
                stats["empty"] += 1
                log.error(f"[{tag}] all fallback failed, empty content: rel={rel}")
            continue

        dest = _os.path.join(dest_dir, rel)
        _os.makedirs(_os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(got_content)

    if need_storage:
        try:
            from src.domains.runtime.storage import get_storage
            storage = get_storage()
        except Exception as e:
            storage = None
            log.error(f"[{tag}] get_storage failed: {e}")

        if storage is not None:
            keys = list(need_storage.keys())
            results = await storage.read_batch(keys)
            log.info(f"[{tag}] batch read: {sum(1 for v in results.values() if v)}/{len(keys)} succeeded")
            for key, rel in need_storage.items():
                content = results.get(key, "")
                if content:
                    dest = _os.path.join(dest_dir, rel)
                    _os.makedirs(_os.path.dirname(dest), exist_ok=True)
                    with open(dest, "w", encoding="utf-8") as f:
                        f.write(content)
                else:
                    stats["storage_fail"] += 1
                    log.error(f"[{tag}] storage read failed: rel={rel}, key={key}")
        else:
            for key, rel in need_storage.items():
                stats["storage_fail"] += 1
                log.error(f"[{tag}] storage unavailable, read failed: rel={rel}, key={key}")

    total_degraded = stats["url_fail"] + stats["storage_fail"] + stats["empty"]
    if total_degraded > 0:
        log.warning(f"[{tag}] degraded: url_fail={stats['url_fail']}, "
                    f"storage_fail={stats['storage_fail']}, empty={stats['empty']}")
        try:
            await client.report_messages(tid, [{
                "type": "text",
                "data": f"⚠️ {tag} 文件降级：URL下载失败 {stats['url_fail']} 个，"
                        f"存储直连失败 {stats['storage_fail']} 个，空内容 {stats['empty']} 个"
            }])
        except Exception:
            pass


def _cleanup_task_workdir(task: dict, env: dict | None = None):
    import os as _os
    import shutil as _shutil
    try:
        from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir
        cleanup_session_tmpdir(env or {})
    except Exception as _tmp_e:
        log.warning(f"session tmpdir cleanup failed for task {task.get('id')}: {_tmp_e}")
    try:
        from src.domains.runtime.agents.executor import note_task_done
        note_task_done(task.get("id") or "")
    except Exception:
        pass
    cwd = task.get("cwd") or ""
    if not cwd or not _os.path.isdir(cwd):
        try:
            _sweep_orphans_bg(cwd, f"task-finalize-{task.get('id') or '?'}")
        except Exception:
            pass
        return
    # 同一 cwd 仍有其它未终态任务（共享工位/后继会话）→ 不删 .skills 等物化目录：
    # 运行中任务的技能与脚本必须持续可读，清理只在该目录引用归零后执行。
    from src.domains.runtime.engine.cleanup import drop_task_materialized_dirs
    _mat_kept = drop_task_materialized_dirs(cwd, exclude_task_id=task.get("id") or "")
    if _mat_kept:
        return
    try:
        from src.domains.runtime.engine import repogit
        _num = repogit.issue_num_from(task.get("issue_id") or "")
        from src.kernel.pr_scope import pr_number_from_env_extra
        _pr = pr_number_from_env_extra(env)
        if not _pr:
            _pr = pr_number_from_env_extra(task.get("env_extra"))
        if _num:
            repogit.remove_issue_worktree_if_pushed(
                task.get("repo_key") or "", task.get("agent_type") or "",
                _num, token=_get_task_token(task), task_id=task.get("id") or "",
                pr_number=_pr)
            _ag = task.get("agent_type") or ""
            if _ag == "coding":
                _linked_wt = (env or {}).get("GRAPE_LINKED_WORKTREES", "") if env else ""
                if not _linked_wt:
                    _linked_wt = (task.get("env_extra") or {}).get("GRAPE_LINKED_WORKTREES", "") if isinstance(task.get("env_extra"), dict) else ""
                if _linked_wt:
                    import json as _json_lr
                    try:
                        for _wt_info in (_json_lr.loads(_linked_wt) if _linked_wt else []):
                            _lrk = _wt_info.get("repo_key") or ""
                            if _lrk:
                                repogit.remove_issue_worktree_if_pushed(
                                    _lrk, "coding", _num,
                                    token=_get_task_token(task),
                                    task_id=task.get("id") or "", pr_number=_pr)
                    except Exception as _le:
                        log.warning(f"linked worktree cleanup failed: {_le}")
        elif _pr:
            repogit.cleanup_pr_worktree(
                task.get("repo_key") or "", task.get("agent_type") or "", _pr,
                token=_get_task_token(task), task_id=task.get("id") or "",
                reason="task_terminal")
    except Exception as e:
        log.warning(f"workdir cleanup failed for task {task.get('id')}: {e}")
    try:
        if _os.path.isdir(cwd) and not _os.listdir(cwd):
            _shutil.rmtree(cwd, ignore_errors=True)
    except Exception:
        pass
    try:
        _sweep_orphans_bg(cwd, f"task-finalize-{task.get('id') or '?'}")
    except Exception:
        pass


def _submit_linked_repo_prs(task: dict, env: dict, main_repo_key: str = ""):
    import os as _os
    import json as _json
    import subprocess as _sp

    if (task.get("agent_type") or "") != "coding":
        return
    _linked_wt_json = env.get("GRAPE_LINKED_WORKTREES", "")
    if not _linked_wt_json:
        return
    try:
        _wts = _json.loads(_linked_wt_json)
    except Exception:
        return
    if not _wts or not isinstance(_wts, list):
        return

    _token = _get_task_token(task)
    try:
        from src.domains.runtime.engine import repogit as _repogit_cache
        _repogit_cache.clear_baseline_push_cache()
    except Exception:
        pass
    _main_repo_key = main_repo_key or (task.get("repo_key") or "")
    _issue_num = ""
    try:
        from src.domains.runtime.engine import repogit
        _issue_num = repogit.issue_num_from(task.get("issue_id") or "")
    except Exception:
        pass
    if not _issue_num:
        log.warning("linked PR: cannot determine issue_num, skip")
        return

    _wt_branch = f"feat/issue-{_issue_num}"
    _bot_name = env.get("BOT_USERNAME") or "grape_bot"
    _results = []

    for wt in _wts:
        if not isinstance(wt, dict):
            continue
        _rk = wt.get("repo_key") or ""
        _wt_dir = wt.get("dir") or ""
        _base_branch = wt.get("branch") or "main"
        if not _rk or not _wt_dir or not _os.path.isdir(_wt_dir):
            log.warning(f"linked PR: skip invalid worktree: rk={_rk} dir={_wt_dir}")
            continue

        from src.domains.runtime.engine.repogit import ensure_feature_branch
        ensure_feature_branch(_wt_dir, _wt_branch, _base_branch, logger=log)

        try:
            _sp.run(["git", "-C", _wt_dir, "config", "user.name", _bot_name],
                    capture_output=True, text=True, timeout=10)
            _sp.run(["git", "-C", _wt_dir, "config", "user.email",
                     f"{_bot_name}@noreply.git.com"],
                    capture_output=True, text=True, timeout=10)

            from src.domains.runtime.engine.repogit import stage_linked_worktree_changes
            _stage = stage_linked_worktree_changes(
                _wt_dir, session_token=env.get("GRAPE_SESSION_TOKEN", ""))
            if not _stage.get("ok"):
                _why = _stage.get("reason") or "stage_failed"
                log.warning(f"linked PR: staging blocked for {_rk}: {_why} "
                            f"hits={_stage.get('hits') or []} "
                            f"error={_stage.get('error') or ''}")
                _results.append({"repo_key": _rk, "status": "failed",
                                 "reason": f"credential/staging guard: {_why}"})
                continue
            _has_staged = _stage["has_staged"]

            _r_ahead = _sp.run(
                ["git", "-C", _wt_dir, "rev-list", "--count",
                 f"origin/{_base_branch}..HEAD"],
                capture_output=True, text=True, timeout=15)
            _ahead = 0
            if _r_ahead.returncode == 0:
                try:
                    _ahead = int((_r_ahead.stdout or "0").strip() or "0")
                except ValueError:
                    _ahead = 0
            else:
                _ahead = 1

            if not _has_staged and _ahead == 0:
                _detail = ("staged only platform assets: "
                           + ", ".join(_stage["assets"][:5])) if _stage["assets"] else "no changes"
                log.info(f"linked PR: no-change skip in {_rk} ({_detail})")
                _results.append({"repo_key": _rk, "status": "skipped", "reason": "no changes"})
                continue

            if _has_staged:
                _msg = f"feat: #{_issue_num} linked repo changes"
                _r_commit = _sp.run(["git", "-C", _wt_dir, "commit", "-m", _msg],
                                    capture_output=True, text=True, timeout=60)
                if _r_commit.returncode != 0:
                    log.warning(f"linked PR: commit failed {_rk}: {(_r_commit.stderr or '')[:200]}")
                    _results.append({"repo_key": _rk, "status": "failed", "reason": "commit failed"})
                    continue

            from src.domains.runtime.engine import branch_guard
            with branch_guard.branch_lease(
                    _rk, _wt_branch, task_id=str(task.get("id") or ""),
                    session_id=str(env.get("GRAPE_ENGINE_SESSION_ID") or "")) as _lease:
                if not _lease.get("ok"):
                    _why = _lease.get("reason") or "branch_locked"
                    log.warning(f"linked PR: branch lease rejected {_rk}:{_wt_branch}: "
                                f"{_why}")
                    _results.append({"repo_key": _rk, "status": "failed",
                                     "reason": f"branch lease: {_why}"})
                    continue
                _r_push = branch_guard.guarded_push(
                    _rk, _wt_branch, _wt_dir, token=_token,
                    requested_branch=_base_branch)
            if not _r_push.get("ok"):
                _err = _r_push.get("message") or "git push failed"
                log.warning(f"linked PR: push failed {_rk}: {_err}")
                from src.domains.runtime.engine.repo_archive_watch import (
                    build_push_failure_entry)
                _entry = build_push_failure_entry(
                    _rk, _r_push, _err, evidence=f"linked-pr push {_wt_branch}",
                    warn=log.warning)
                _results.append(_entry)
                continue

            from src.domains.runtime.vcs.api_client import create_pr_for_repo
            _pr_title = f"feat: #{_issue_num} linked repo ({_rk})"
            _pr_body = (f"跨仓库需求开发 PR（Issue #{_issue_num}）\n\n"
                        f"由 coding agent 自动提交，关联主仓库 {_main_repo_key or _rk}。\n\n"
                        f"Closes #{_issue_num}")
            _pr_result = create_pr_for_repo(
                repo_key=_rk, token=_token,
                title=_pr_title, head=_wt_branch, base=_base_branch,
                body=_pr_body, origin_task=str(task.get("id") or ""))
            if isinstance(_pr_result, dict) and "error" not in _pr_result:
                _pr_num = _pr_result.get("number") or ""
                _pr_url = _pr_result.get("html_url") or ""
                log.info(f"linked PR: created #{_pr_num} for {_rk}: {_pr_url}")
                _results.append({"repo_key": _rk, "status": "created",
                                 "pr_number": _pr_num, "pr_url": _pr_url})
            else:
                _err = _pr_result.get("error", "unknown") if isinstance(_pr_result, dict) else "unknown"
                log.warning(f"linked PR: create_pr failed {_rk}: {_err}")
                _results.append({"repo_key": _rk, "status": "failed", "reason": f"PR create: {_err}"})
        except Exception as e:
            log.warning(f"linked PR: error for {_rk}: {e}")
            _results.append({"repo_key": _rk, "status": "error", "reason": str(e)[:200]})

    task["_linked_pr_results"] = _results
    _created = [r for r in _results if r.get("status") == "created"]
    _skipped = [r for r in _results if r.get("status") == "skipped"]
    _failed = [r for r in _results if r.get("status") in ("failed", "error")]
    log.info(f"linked PR summary: {len(_created)} created, {len(_skipped)} skipped, {len(_failed)} failed")


def _prepare_codearts_data_dir(tid: str, cwd: str) -> str:
    import os as _os
    _tasks_base = _os.environ.get("CODEARTS_TASKS_DIR", "/var/cache/codearts-tasks")
    _data_dir = _os.path.join(_tasks_base, tid)
    _cli_data = _os.path.join(_data_dir, "cli-data")
    _perm_dir = _os.path.join(_cli_data, "storage", "permission")
    _os.makedirs(_perm_dir, exist_ok=True)
    for _fname in ("global.json", "config.json"):
        _f = _os.path.join(_perm_dir, _fname)
        if not _os.path.exists(_f):
            with open(_f, "w", encoding="utf-8") as f:
                json.dump(_CODEARTS_ALLOW_PERMS, f, indent=2)
    _sandbox_dir = _os.path.join(_cli_data, "storage", "sandbox")
    _os.makedirs(_sandbox_dir, exist_ok=True)
    _sandbox_cfg = _os.path.join(_sandbox_dir, "config.json")
    if not _os.path.exists(_sandbox_cfg):
        with open(_sandbox_cfg, "w", encoding="utf-8") as f:
            f.write('{"network_policy": "allow_all"}')
    from src.domains.runtime.engine.codearts import write_trust_settings
    write_trust_settings(_cli_data, [cwd])
    _home = _os.path.expanduser("~")
    _host_cli = _os.path.join(_home, ".codeartsdoer", "cli-data")
    _sandbox_runner = _os.path.join(_cli_data, "sandbox_runner")
    if not _os.path.exists(_sandbox_runner) and _os.path.isdir(_os.path.join(_host_cli, "sandbox_runner")):
        _os.symlink(_os.path.join(_host_cli, "sandbox_runner"), _sandbox_runner)
    _sys_skills = _os.path.join(_cli_data, "system", "skills")
    if not _os.path.exists(_sys_skills) and _os.path.isdir(_os.path.join(_host_cli, "system", "skills")):
        _os.makedirs(_os.path.join(_cli_data, "system"), exist_ok=True)
        _os.symlink(_os.path.join(_host_cli, "system", "skills"), _sys_skills)
    return _cli_data


def _worker_skill_bound_id_hint(task: dict) -> str:
    from src.domains.runtime.engine.skill_materialize import skill_detail_hint
    return skill_detail_hint(task.get("skill_id") or 0)


def _resolve_task_skill_tier(task: dict) -> dict:
    """任务绑定的技能档位 `{scope, owner_id, skill_path}`。

    物化入口与读侧（prompt 技能路径、CLI 卡判定）必须用同一档位解析：读侧漏传时，
    同名跨档目录并存下按名反查歧义返回空、prompt 指回不存在的 `<root>/<name>`
    （Issue #6837）。结果缓存进 task，同一次执行只回查一次技能行；载荷携带的
    scope/owner 是 worker 无库时的兜底，技能行可解析时以行为准。
    """
    _cached = (task or {}).get("_skill_tier")
    if isinstance(_cached, dict) and "scope" in _cached:
        return _cached
    tier = {
        "scope": str(task.get("skill_scope") or task.get("scope") or ""),
        "owner_id": str(task.get("skill_owner") or task.get("owner_id") or ""),
        "skill_path": str(task.get("skill_path") or ""),
    }
    from src.domains.runtime.engine.skill_materialize import resolve_skill_tier
    _row = resolve_skill_tier(task.get("skill_id") or 0)
    for _key in ("scope", "owner_id", "skill_path"):
        if _row.get(_key):
            tier[_key] = _row[_key]
    task["_skill_tier"] = tier
    return tier


def _materialized_source_scope(task: dict) -> str:
    """本次物化实际生效的档位（写侧事实 `_skill_materialize_meta.source.scope`）。

    官方回退把技能落在 official 档，读侧按绑定档二次推导会得出与落盘相反的结论
    （Issue #6837）。无落盘事实（未物化/旧载荷）时返回空串，调用方回落既有口径。
    """
    _src = ((task or {}).get("_skill_materialize_meta") or {}).get("source") or {}
    _scope = str(_src.get("scope") or "").strip()
    return "" if _scope in ("", "unknown") else _scope


def _worker_skill_repull_after_empty(task: dict, env: dict, skill_dir: str,
                                     stage: str = "") -> bool:
    from src.domains.runtime.engine.skill_materialize import SKILL_MD_FILENAME
    _rp = _repull_bound_skill(task, skill_dir, str(task.get("id") or ""),
                              stage=stage)
    if _rp.get("status") != "ok":
        return False
    task["_skill_repull"] = _rp
    task["_skill_materialize"] = {
        "status": "recovered",
        "detail": (f"empty {SKILL_MD_FILENAME} recovered by re-pull from "
                   f"{_rp.get('source') or 'registry'}"),
        "skill_dir": skill_dir,
        "skill_id": int(task.get("skill_id") or 0),
    }
    env["DEVOPS_SKILLS_DIR"] = skill_dir
    log.warning(f"[skill] empty {SKILL_MD_FILENAME} recovered by re-pull: "
                f"source={_rp.get('source') or '-'}")
    return True


def _worker_skill_failure_meta(skill_meta: dict, skill_name: str) -> dict:
    _failures = (skill_meta or {}).get("failures") or {}
    return _failures.get(skill_name) or next(iter(_failures.values()), {})


def _worker_skill_fallback_official(skill_meta: dict, fb_source: dict,
                                    skill_dir: str, task: dict, env: dict,
                                    scope: str = "", owner_id: str = "") -> dict:
    from src.domains.runtime.engine.skill_materialize import (
        SCOPE_OFFICIAL, official_fallback_allowed)
    if not official_fallback_allowed(scope):
        return {"status": "degraded", "detail": (
            f"official skill package fallback skipped for bound scope "
            f"'{scope}' (Issue #6837: bound user/repo tier must not "
            f"execute a same-name/checker official package)")}
    _skill_name = task.get("skill") or ""
    _fb_info = task.get("skill_fallback") or {}
    _fb_name = str(_fb_info.get("skill_name") or "")
    _fb_id = int(_fb_info.get("skill_id") or 0)
    try:
        from src.kernel.config import resolve_official_skill_path
        _official = resolve_official_skill_path(_skill_name)
    except Exception as _e:
        log.warning(f"[skill] official resolve failed: {_e}")
        _official = ""
    if not _official and _fb_name:
        try:
            from src.kernel.config import resolve_official_skill_path as _resolve
            _official = _resolve(_fb_name)
        except Exception as _e:
            log.warning(f"[skill] checker resolve failed: {_e}")
            _official = ""
    if _official and os.path.isfile(_official):
        from src.domains.runtime.engine.skill_materialize import materialize_skill_dir_atomic
        _dst_name = os.path.basename(os.path.dirname(_official)) or _skill_name
        _ok, _r = materialize_skill_dir_atomic(
            skill_dir, _dst_name, os.path.dirname(_official),
            scope=(SCOPE_OFFICIAL if scope else ""), meta=skill_meta,
            skill_id=(0 if _dst_name == _skill_name else _fb_id),
            owner_id=owner_id)
        if _ok:
            env["DEVOPS_SKILLS_DIR"] = skill_dir
            # 同名官方包回退 → official/0；agent_type 检查器回退（异名）→
            # official + 检查器 skill_id（与共享物化实现口径一致）。
            fb_source["skill_name"] = _dst_name
            fb_source["scope"] = "official"
            fb_source["skill_id"] = 0 if _dst_name == _skill_name else _fb_id
            # 回退落盘即声明档位事实：读侧（prompt 绑定、执行门禁）据此探测。
            # 只声明异名回退会让同名回退的读侧回落到绑定档目录，把「已落
            # official 档」判成未物化，继而把官方内容复制进绑定档（Issue #6837）。
            task["skill_fallback"] = {
                "skill_name": _dst_name, "skill_id": fb_source["skill_id"]}
            if _dst_name != _skill_name:
                return {"status": "fallback", "detail": (
                    f"skill '{_skill_name}' not found; materialized official checker "
                    f"'{_dst_name}' (fetch via `grape skills detail --skill_id {_fb_id}`) "
                    f"at DEVOPS_SKILLS_DIR/{_dst_name}")}
            return {"status": "fallback", "detail": "official skill package materialized"}
        return {"status": "degraded", "detail": f"official fallback failed: {_r}"}
    return {"status": "degraded", "detail": (
        "official skill package not found"
        + (f"; checker '{_fb_name}' unavailable (fetch via "
           f"`grape skills detail --skill_id {_fb_id}`)" if _fb_name else ""))}


def _worker_skill_fetch_obs_zip(skill_obs_url: str, task: dict) -> str | None:
    global _OBS_FAIL_STREAK, _OBS_OK_STREAK, _OBS_FALLBACK
    raw = _fetch_skill_zip(skill_obs_url, task_id=task.get("id", ""))
    if raw:
        skill_zip_b64 = _b64.b64encode(raw).decode()
        _OBS_FAIL_STREAK = 0
        _OBS_OK_STREAK += 1
        if _OBS_OK_STREAK >= _OBS_FALLBACK_THRESHOLD and _OBS_FALLBACK:
            _OBS_FALLBACK = False
            _OBS_OK_STREAK = 0
            log.info("[skill] OBS 直连恢复（连续 3 次成功）")
        return skill_zip_b64
    log.warning(f"[skill] OBS 直连+代拉均失败, task={task.get('id')} url={skill_obs_url[:60]}...")
    _OBS_FAIL_STREAK += 1
    _OBS_OK_STREAK = 0
    if _OBS_FAIL_STREAK >= _OBS_FALLBACK_THRESHOLD and not _OBS_FALLBACK:
        _OBS_FALLBACK = True
        _OBS_FAIL_STREAK = 0
        log.warning("[skill] OBS 直连不稳定，降级为服务端代拉（prefer_fallback）")
    return None


def _worker_skill_write_fallback(skill_meta: dict, skill_dir: str,
                                 skill_name: str, reason: str, stage: str,
                                 skill_id: int, scope: str = "",
                                 owner_id: str = "") -> None:
    from src.domains.runtime.engine.skill_materialize import write_skill_fallback
    _fail_meta = _worker_skill_failure_meta(skill_meta, skill_name)
    write_skill_fallback(skill_dir, skill_name, reason, stage=stage,
                         scope=scope, owner_id=owner_id,
                         skill_id=skill_id,
                         version=_fail_meta.get("version") or "",
                         missing=_fail_meta.get("missing") or [])


def _worker_skill_materialize_zip(task: dict, env: dict, skill_dir: str,
                                  skill_zip_b64: str, skill_scope: str,
                                  skill_id: int, skill_meta: dict,
                                  fb_source: dict, notes: list,
                                  owner_id: str = "") -> None:
    from src.domains.runtime.engine.skill_materialize import (
        materialize_skill_zip_atomic, official_fallback_allowed,
        skill_entry_unreadable, skill_recovery_hint_text)
    raw = _b64.b64decode(skill_zip_b64)
    _ok_zip, _skills_ok, _reason = materialize_skill_zip_atomic(
        skill_dir, raw, baseline_dir="", scope=skill_scope, meta=skill_meta,
        skill_id=skill_id, owner_id=owner_id)
    _target_skill = task.get("skill") or ""
    if _ok_zip and _target_skill and _target_skill not in _skills_ok:
        _fb_info = task.get("skill_fallback") or {}
        _fb_hit = str(_fb_info.get("skill_name") or "")
        if _fb_hit and _fb_hit in _skills_ok and official_fallback_allowed(skill_scope):
            log.info(f"[skill] target '{_target_skill}' miss, checker '{_fb_hit}' materialized")
            fb_source["skill_name"] = _fb_hit
            fb_source["scope"] = "official"
            fb_source["skill_id"] = int(_fb_info.get("skill_id") or 0)
            notes.append(
                f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                f"(fallback): skill '{_target_skill}' not found; materialized official "
                f"checker '{_fb_hit}' for agent_type '{task.get('agent_type', '')}' "
                f"instead (fetch via `grape skills detail --skill_id "
                f"{_fb_info.get('skill_id', 0)}`). Read "
                f"DEVOPS_SKILLS_DIR/{_fb_hit}/SKILL.md instead.")
        else:
            _ok_zip = False
            _reason = (f"target skill '{_target_skill}' not in materialized list "
                       f"[{', '.join(_skills_ok)}]")
            log.warning(f"[skill] zip partial success misses target: {_reason}")
    if _ok_zip:
        env["DEVOPS_SKILLS_DIR"] = skill_dir
        if _reason:
            log.warning(f"[skill] partial zip materialize: {_reason}")
        return
    log.warning(f"[skill] zip materialize failed: {_reason}")
    if (skill_entry_unreadable(skill_meta, _target_skill)
            and _worker_skill_repull_after_empty(task, env, skill_dir, "zip_b64")):
        return
    _fb_status = _worker_skill_fallback_official(
        skill_meta, fb_source, skill_dir, task, env,
        scope=skill_scope, owner_id=owner_id)
    _sid_text = f" skill_id={skill_id}" if skill_id else ""
    _recovery_dst = resolve_skill_recovery_dst(
        skill_dir, _target_skill, skill_scope, owner_id)
    notes.append(
        f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir}"
        f"{_sid_text} ({_fb_status.get('status')}): zip materialize failed "
        f"({_reason}); {_fb_status.get('detail', '')}."
        f"{_worker_skill_bound_id_hint(task)} If skill files under this path are missing, "
        f"recover the full skill package using the steps below. "
        f"{skill_recovery_hint_text(_target_skill, skill_dir, dst=_recovery_dst)}")
    if _fb_status.get("status") == "degraded":
        _worker_skill_write_fallback(
            skill_meta, skill_dir, _target_skill,
            f"zip materialize failed: {_reason}", "zip_b64", skill_id,
            scope=skill_scope, owner_id=owner_id)


def _worker_skill_materialize_files(task: dict, env: dict, skill_dir: str,
                                    skill_scope: str, skill_id: int,
                                    skill_meta: dict, fb_source: dict,
                                    notes: list, owner_id: str = "") -> None:
    from src.domains.runtime.engine.skill_materialize import (
        materialize_skill_files_atomic, materialize_skill_zip_atomic,
        skill_entry_unreadable, skill_recovery_hint_text)
    skill_files = json.loads(task.get("skill_files") or "{}")
    # 引用单写格式 {"<skill>": {"__obs_key__": ...}}：内容不内联 DB，
    # 按对象键现拉原始 zip（含二进制，优于文本物化）。老 worker 不识别此
    # 标记时（物化出一个 __obs_key__ 文件，无害），实际任务仍走
    # skill_obs_url 直连 / 服务端代拉，本分支只在 ①② 都失败时到达。
    _ref_key = _select_obs_ref_key(skill_files, task.get("skill") or "")
    _ref_zip_ok = False
    if _ref_key:
        raw = _fetch_skill_zip_by_key(_ref_key, task_id=task.get("id", ""))
        if raw:
            _ok_ref, _inst_ref, _reason_ref = materialize_skill_zip_atomic(
                skill_dir, raw, baseline_dir="", scope=skill_scope,
                meta=skill_meta, skill_id=skill_id, owner_id=owner_id)
            _target_ref = task.get("skill") or ""
            if _ok_ref and (not _target_ref or _target_ref in _inst_ref):
                _ref_zip_ok = True
                skill_files = {}
                log.info(f"[skill] __obs_key__ zip 物化成功: skills={_inst_ref}")
            else:
                log.warning(f"[skill] __obs_key__ zip 物化未命中目标技能: "
                            f"ok={_ok_ref} installed={_inst_ref} reason={_reason_ref[:120]}")
        else:
            log.warning(f"[skill] __obs_key__ 拉取失败, task={task.get('id')} key={_ref_key[:60]}")
    _per_skill = []
    for _sn, files in skill_files.items():
        _ok_s, _r_s = materialize_skill_files_atomic(
            skill_dir, _sn, files or {},
            baseline_dir="", scope=skill_scope, meta=skill_meta,
            skill_id=skill_id, owner_id=owner_id)
        _per_skill.append((_sn, _ok_s, _r_s))
        if not _ok_s:
            log.warning(f"[skill] skill_files materialize failed for {_sn}: {_r_s}")
    _failed = [(_sn, _r) for _sn, _ok_f, _r in _per_skill if not _ok_f]
    _reason = "; ".join(f"{_sn}: {_r}" for _sn, _r in _failed)
    _ok_files = not _failed
    if (_ok_files and not skill_files and not _ref_zip_ok
            and (task.get("skill") or "")):
        _ok_files = False
        _reason = "skill obs url fetch failed and skill_files empty"
    if _ok_files:
        env["DEVOPS_SKILLS_DIR"] = skill_dir
        return
    _skill_name = task.get("skill") or ""
    if (skill_entry_unreadable(skill_meta, _skill_name)
            and _worker_skill_repull_after_empty(task, env, skill_dir, "skill_files")):
        return
    _fb_status = _worker_skill_fallback_official(
        skill_meta, fb_source, skill_dir, task, env,
        scope=skill_scope, owner_id=owner_id)
    _sid_text = f" skill_id={skill_id}" if skill_id else ""
    _recovery_dst = resolve_skill_recovery_dst(
        skill_dir, _skill_name, skill_scope, owner_id)
    notes.append(
        f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir}"
        f"{_sid_text} ({_fb_status.get('status')}): skill_files materialize "
        f"failed ({_reason}); {_fb_status.get('detail', '')}."
        f"{_worker_skill_bound_id_hint(task)} If skill files under this path are missing, "
        f"recover the full skill package using the steps below. "
        f"{skill_recovery_hint_text(_skill_name, skill_dir, dst=_recovery_dst)}")
    if _fb_status.get("status") == "degraded":
        _worker_skill_write_fallback(
            skill_meta, skill_dir, _skill_name, _reason, "skill_files", skill_id,
            scope=skill_scope, owner_id=owner_id)


def _worker_skill_update_meta(task: dict, skill_dir: str, skill_meta: dict,
                              fb_source: dict, skill_scope: str,
                              skill_id: int, owner_id: str = "") -> None:
    from src.domains.runtime.engine.skill_materialize import (
        SCOPE_OFFICIAL, build_skill_drift_and_source, resolve_materialized_dir,
        skill_md_readable)
    _final_skill = (fb_source.get("skill_name") or task.get("skill") or "")
    _final_id = fb_source.get("skill_id", skill_id) if fb_source else skill_id
    _final_scope = (fb_source.get("scope", skill_scope)
                    if fb_source else skill_scope)
    _final_owner = ((SCOPE_OFFICIAL if _final_scope == SCOPE_OFFICIAL
                     else owner_id) if fb_source else owner_id)
    if _final_skill and skill_md_readable(os.path.join(
            resolve_materialized_dir(skill_dir, _final_skill, _final_scope,
                                     _final_owner), "SKILL.md")):
        try:
            skill_meta.update(build_skill_drift_and_source(
                skill_dir, _final_skill, _final_id, _final_scope,
                task.get("agent_type") or "", owner_id=_final_owner))
        except Exception as _sme:
            log.warning(f"[skill] drift/source build failed: {_sme}")


def _materialize_worker_skill(task: dict, env: dict, prompt: str, skill_dir: str) -> str:
    from src.domains.runtime.engine.skill_materialize import (
        SCOPE_OFFICIAL,
        emit_cli_card_pointer,
        is_soul_only_task,
        official_fallback_allowed,
        write_skill_fallback,
    )
    if is_soul_only_task(task.get("skill") or "", env=env):
        log.info(f"soul_node_skip_materialize task={task.get('id') or '-'} "
                 f"agent={task.get('agent_type') or '-'} "
                 f"soul_hash={env.get('GRAPE_SOUL_HASH') or '-'} "
                 f"reason=node has soul but no skill")
        env["DEVOPS_SKILLS_DIR"] = skill_dir
        prompt = emit_cli_card_pointer(prompt, skill_dir,
                                       task.get("agent_type") or "")
        task["_skill_materialize_meta"] = {}
        return prompt
    _skill_id = int(task.get("skill_id") or 0)
    # Issue #6837：物化异常分支同样要消费最终来源（CLI 卡判定），先给降级缺省，
    # 避免异常早于解析时引用未绑定名。
    _final_skill = ""
    _final_scope = ""
    _final_owner = ""
    # Issue #6837：异常分支的 FALLBACK.md 也要落在绑定档目录，档位在 try 外先解析。
    _tier = _resolve_task_skill_tier(task)
    _skill_scope = _tier["scope"]
    _skill_owner = _tier["owner_id"]
    try:
        _skill_notes = []
        # Issue #1635：来源溯源 + 双向漂移校验（scope 由 skill_id 解析，失败则跳过）
        # 来源行/漂移校验的 scope 与注册路径：worker 无库时 get_skill_by_id 解析失败
        # 会使 scope 未知、来源行缺字段，故先以任务载荷携带的值兜底（服务端 claim 时
        # 随载荷下发），DB 可解析时再覆盖。
        _skill_path = _tier["skill_path"]
        _skill_meta: dict = {}
        _fb_source: dict = {}

        skill_obs_url = task.get("skill_obs_url") or ""
        skill_zip_b64 = (_worker_skill_fetch_obs_zip(skill_obs_url, task)
                         if skill_obs_url else None)
        if skill_zip_b64:
            _worker_skill_materialize_zip(
                task, env, skill_dir, skill_zip_b64, _skill_scope,
                _skill_id, _skill_meta, _fb_source, _skill_notes,
                owner_id=_skill_owner)
        else:
            _worker_skill_materialize_files(
                task, env, skill_dir, _skill_scope, _skill_id,
                _skill_meta, _fb_source, _skill_notes,
                owner_id=_skill_owner)
        if _skill_notes:
            prompt += "".join(_skill_notes)
        _worker_skill_update_meta(
            task, skill_dir, _skill_meta, _fb_source, _skill_scope, _skill_id,
            owner_id=_skill_owner)
        task["_skill_materialize_meta"] = _skill_meta
        _final_skill = (_fb_source.get("skill_name") or task.get("skill") or "")
        _final_scope = (_fb_source.get("scope", _skill_scope)
                        if _fb_source else _skill_scope)
        _final_owner = ((SCOPE_OFFICIAL if _final_scope == SCOPE_OFFICIAL
                         else _skill_owner) if _fb_source else _skill_owner)
    except Exception as e:
        log.warning(f"skill materialize failed: {e}")
        write_skill_fallback(skill_dir, task.get("skill") or "",
                             f"materialize exception: {e}", stage="exception",
                             skill_id=_skill_id,
                             scope=_skill_scope, owner_id=_skill_owner)
    if env.get("DEVOPS_SKILLS_DIR") == skill_dir and _final_skill:
        prompt = emit_cli_card_pointer(prompt, skill_dir,
                                       task.get("agent_type") or "",
                                       skill_name=_final_skill,
                                       scope=_final_scope, owner_id=_final_owner)
    return prompt


_SKILL_FILE_LINE_RE = re.compile(r"(Skill file:\s*)(\S+?)/SKILL\.md")
# 远端 autopilot 的 prompt 模板按中文形态拼技能路径（scheduler._build_autopilot_prompt）；
# 两种形态都要能同源化，否则该链上的 Agent 读不到档位目录（Issue #6837）。
_SKILL_FILE_LINE_ZH_RE = re.compile(r"(Skill 文件：\s*)(\S+?)/SKILL\.md")
_SKILL_FILE_LINE_RES = (_SKILL_FILE_LINE_RE, _SKILL_FILE_LINE_ZH_RE)
_SKILL_SAME_DIR_RE = re.compile(r"(same directory as\s+)(\S+?)(?=[;\s])")


def _skill_root_readable(root: str, skill_name: str, scope: str = "",
                         owner_id: str = "") -> bool:
    if not (root and skill_name):
        return False
    from src.domains.runtime.engine.skill_materialize import (
        resolve_materialized_dir, skill_md_readable)
    return skill_md_readable(
        os.path.join(resolve_materialized_dir(root, skill_name, scope, owner_id),
                     "SKILL.md"))


def _resolve_prompt_skill_root(env: dict, skill_dir: str, skill_name: str,
                               env_dir: str | None = None, scope: str = "",
                               owner_id: str = "") -> str:
    if env_dir is None:
        env_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip()
    if _skill_root_readable(env_dir, skill_name, scope, owner_id):
        return env_dir
    if _skill_root_readable(skill_dir, skill_name, scope, owner_id):
        return skill_dir
    return ""


def _effective_prompt_skill_binding(task: dict, env: dict, skill_dir: str,
                                     skill_name: str,
                                     env_dir: str) -> tuple:
    """prompt 应引用的技能 `(name, scope, owner_id)`；无可读 SKILL.md → 全空。

    绑定档位未物化时按写侧落盘事实 `_skill_materialize_meta.source.scope` 定位本次
    实际落盘的档位（回退包落 official 档），再用声明的回退名（同名回退与绑定名相同）
    按 official 档、绑定档探测。只按绑定档推导会把已落的回退包判成未物化
    （Issue #6837）。
    """
    from src.domains.runtime.engine.skill_materialize import (
        SCOPE_OFFICIAL, official_fallback_allowed)
    _tier = _resolve_task_skill_tier(task)
    _scope, _owner = _tier["scope"], _tier["owner_id"]
    if _resolve_prompt_skill_root(env, skill_dir, skill_name, env_dir=env_dir,
                                  scope=_scope, owner_id=_owner):
        return skill_name, _scope, _owner
    # 官方回退只对 official 档或无档位旧载荷成立；user/repo 档主来源失败走 degraded，
    # 不得借声明/落盘事实把同名官方包当成可读绑定（Issue #6837）。
    if not official_fallback_allowed(_scope):
        return "", "", ""
    _fb_name = str(((task or {}).get("skill_fallback") or {}).get("skill_name")
                   or "").strip()
    _candidates = []
    # 写侧落盘事实优先：回退把技能落在 official 档，按绑定档探测会判成未物化
    # （Issue #6837）。旧载荷可能未声明回退名，落盘事实同样能定位到落盘目录。
    _src_scope = _materialized_source_scope(task)
    if _src_scope:
        _candidates.append((_fb_name or skill_name, _src_scope,
                            "" if _src_scope == SCOPE_OFFICIAL else _owner))
    if _fb_name:
        _candidates.append((_fb_name, SCOPE_OFFICIAL, ""))
        _candidates.append((_fb_name, _scope, _owner))
    for _cand_name, _cand_scope, _cand_owner in _candidates:
        if _resolve_prompt_skill_root(env, skill_dir, _cand_name,
                                      env_dir=env_dir, scope=_cand_scope,
                                      owner_id=_cand_owner):
            return _cand_name, _cand_scope, _cand_owner
    return "", "", ""


def _prompt_referenced_skill_roots(prompt: str) -> list:
    _roots = []
    for _line_re in _SKILL_FILE_LINE_RES:
        for _m in _line_re.finditer(prompt or ""):
            _p = os.path.dirname(_m.group(2) or "")
            if _p and _p not in _roots:
                _roots.append(_p)
    for _m in _SKILL_SAME_DIR_RE.finditer(prompt or ""):
        _p = _m.group(2)
        if _p and _p not in _roots:
            _roots.append(_p)
    return _roots


def _normalize_prompt_skill_path(task: dict, env: dict, prompt: str,
                                 skill_dir: str) -> str:
    try:
        _skill_name = str(task.get("skill") or "").strip()
        if not prompt or not _skill_name:
            return prompt
        _env_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip()
        _tier = _resolve_task_skill_tier(task)
        _tier_scope, _tier_owner = _tier["scope"], _tier["owner_id"]
        _eff_name, _eff_scope, _eff_owner = _effective_prompt_skill_binding(
            task, env, skill_dir, _skill_name, _env_dir)
        if _eff_name:
            _authoritative_root = _resolve_prompt_skill_root(
                env, skill_dir, _eff_name, env_dir=_env_dir,
                scope=_eff_scope, owner_id=_eff_owner)
            # Issue #6837：物化目录按档位定名，prompt 里的技能子目录需用实际落盘名，
            # 而非技能名（否则按 <root>/<name>/SKILL.md 读不到档位目录）。
            from src.domains.runtime.engine.skill_materialize import (
                resolve_materialized_dir as _rmd_norm,
                rewrite_prompt_skill_layout)
            _eff_subdir = os.path.basename(
                _rmd_norm(_authoritative_root, _eff_name,
                          _eff_scope, _eff_owner)) or _eff_name
            _rewrote = False
            for _ref in _prompt_referenced_skill_roots(prompt):
                if _ref == _authoritative_root:
                    if _eff_name == _skill_name and _eff_subdir == _skill_name:
                        continue
                    # 权威根目录但行内仍为绑定名/技能名（异名回退或档位目录）→ 落入重写
                elif _skill_root_readable(
                        _ref, _skill_name, _tier_scope, _tier_owner) or \
                        _skill_root_readable(_ref, _eff_name, _eff_scope,
                                             _eff_owner):
                # （含 _ref == 权威根目录但行内仍为绑定名的异名回退形态）
                    continue
                def _repl(m, _r=_ref):
                    _p = m.group(2) or ""
                    if os.path.dirname(_p) == _r and (
                            _r != _authoritative_root
                            or os.path.basename(_p) != _eff_subdir):
                        return (f"{m.group(1)}{_authoritative_root}/"
                                f"{_eff_subdir}/SKILL.md")
                    return m.group(0)
                _new_prompt = prompt
                for _line_re in _SKILL_FILE_LINE_RES:
                    _new_prompt = _line_re.sub(_repl, _new_prompt)
                if _ref != _authoritative_root:
                    _same_dir_re = re.compile(
                        rf"(same directory as ){re.escape(_ref)}(?![\w./-])")
                    _new_prompt = _same_dir_re.sub(
                        lambda m, _a=_authoritative_root: f"{m.group(1)}{_a}",
                        _new_prompt)
                if _new_prompt != prompt:
                    prompt = _new_prompt
                    _rewrote = True
                    log.warning(
                        f"[skill] #4186 prompt skill path realigned: "
                        f"'{_ref}' not readable, rewritten to "
                        f"'{_authoritative_root}' (skill '{_eff_name}') "
                        f"(route name != agent type)")
            if _eff_subdir != _skill_name:
                # 异名回退或档位目录：layout 行的相对技能目录（英文模板与 autopilot
                # 中文模板两形态）同样改写到实际落盘名。
                _layout_prompt = rewrite_prompt_skill_layout(
                    prompt, _skill_name, _eff_subdir)
                if _layout_prompt != prompt:
                    prompt = _layout_prompt
                    _rewrote = True
            if _rewrote and "[Skill Materialization Notice]" not in prompt:
                prompt += (
                    f"\n\n[Skill Materialization Notice] "
                    f"DEVOPS_SKILLS_DIR={_authoritative_root} "
                    f"(aligned): the skill path previously injected into this prompt "
                    f"did not match the actually materialized workspace directory; "
                    f"it has been rewritten to the readable path above. Read "
                    f"{_authoritative_root}/{_eff_subdir}/SKILL.md directly.")
            return prompt
        _fallback_dir = _env_dir or skill_dir
        _recovery_dst = resolve_skill_recovery_dst(
            _fallback_dir, _skill_name, _tier_scope, _tier_owner)
        try:
            from src.domains.runtime.engine.skill_materialize import skill_detail_hint
            _id_hint = skill_detail_hint((task or {}).get("skill_id") or 0)
        except Exception:
            _id_hint = ""
        prompt += (
            f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={_fallback_dir} "
            f"(degraded): skill '{_skill_name}' SKILL.md is not readable under the "
            f"injected skill path or DEVOPS_SKILLS_DIR on this worker; the injected "
            f"path may point to a directory that was never materialized here.{_id_hint} "
            f"Recover the full skill package using the steps below. "
            f"{skill_recovery_hint_text(_skill_name, _fallback_dir, dst=_recovery_dst)}")
        log.warning(f"[skill] #4186 no readable SKILL.md for '{_skill_name}' "
                    f"(skill_dir={skill_dir}, DEVOPS_SKILLS_DIR={_env_dir or 'unset'})")
        return prompt
    except Exception as _e:
        log.warning(f"[skill] #4186 prompt skill path normalize failed: {_e}")
        try:
            _exc_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip() \
                or skill_dir
            try:
                _exc_skill = str(task.get("skill") or "").strip()
            except Exception:
                _exc_skill = ""
            if "[Skill Materialization Notice]" not in prompt:
                try:
                    from src.domains.runtime.engine.skill_materialize import skill_detail_hint
                    _id_hint = skill_detail_hint((task or {}).get("skill_id") or 0)
                except Exception:
                    _id_hint = ""
                try:
                    _exc_tier = _resolve_task_skill_tier(task or {})
                except Exception:
                    _exc_tier = {"scope": "", "owner_id": ""}
                _exc_dst = resolve_skill_recovery_dst(
                    _exc_dir, _exc_skill, _exc_tier["scope"], _exc_tier["owner_id"])
                prompt += (
                    f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={_exc_dir} "
                    f"(degraded): prompt skill path normalization failed "
                    f"({_e}); the injected skill path may be unreadable.{_id_hint} "
                    f"Recover the full skill package using the steps below. "
                    f"{skill_recovery_hint_text(_exc_skill, _exc_dir, dst=_exc_dst)}")
        except Exception as _e2:
            log.warning(f"[skill] #4186 degraded note append failed: {_e2}")
        return prompt


def _repull_bound_skill(task: dict, skill_dir: str, tid: str = "",
                        engine_name: str = "", stage: str = "") -> dict:
    from src.domains.runtime.engine.skill_materialize import (
        build_repull_fetch, repull_registered_skill)
    _name = (task.get("skill") or "").strip()
    _obs_url = str(task.get("skill_obs_url") or "")
    # 与物化路径同一取键判据：多技能载荷只认绑定技能名，不取首个键。
    _obs_key = _select_obs_ref_key(task.get("skill_files"), _name)
    _task_id = str(task.get("id") or tid or "")
    _path = str(task.get("skill_path") or "")
    if _path and os.path.isfile(_path):
        _path = os.path.dirname(_path)
    if _path and not os.path.isdir(_path):
        _path = ""

    _tier = _resolve_task_skill_tier(task)
    _out = repull_registered_skill(
        skill_dir, _name, skill_id=int(task.get("skill_id") or 0),
        scope=_tier["scope"], owner_id=_tier["owner_id"],
        fetch_zip=build_repull_fetch(
            zip_url=_obs_url, obs_key=_obs_key,
            fetch_url=lambda _u: _fetch_skill_zip(_u, task_id=_task_id),
            fetch_key=lambda _k: _fetch_skill_zip_by_key(_k, task_id=_task_id)),
        source_dir=_path, meta=task.get("_skill_materialize_meta") or {},
        stage=stage or "consistency_gate")
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(_task_id, {
            "error_code": "SKILL_REPULL",
            "ts": _datetime.datetime.now(_datetime.timezone.utc).isoformat(),
            "skill": _name,
            "skill_id": int(_out.get("skill_id") or 0),
            "scope": _out.get("scope") or "",
            "engine": engine_name or "",
            "source": _out.get("source") or "",
            "attempts": int(_out.get("attempts") or 0),
            "result": _out.get("status") or "",
            "cause": _out.get("cause") or "",
            "rate_limited": bool(_out.get("rate_limited")),
            "detail": (_out.get("detail") or "")[:200],
        })
    except Exception as _te:
        log.warning(f"[skill] task {tid}: repull trail write failed: {_te}")
    return _out


async def _skill_consistency_gate(client, tid: str, task: dict, skill_dir: str, _res,
                                  env: dict | None = None,
                                  engine_name: str = "") -> dict | None:
    try:
        from src.domains.runtime.engine.skill_materialize import (verify_skill_execution_consistency,
                                                   skill_mismatch_error,
                                                   apply_repull_verdict)
        from src.domains.runtime.engine.task_log_stream import build_skill_source_message
        _bound_task = (task.get("skill") or "").strip()
        _bound_env = ((env or {}).get("GRAPE_BOUND_SKILL") or "").strip()
        if _bound_task and _bound_env and _bound_task != _bound_env:
            _x_reason = (f"bound skill sources disagree: task.skill='{_bound_task}' "
                         f"but env GRAPE_BOUND_SKILL='{_bound_env}'; refusing execution "
                         f"to prevent wrong-skill run (Issue #887)")
            log.error(f"[skill] task {tid} refused to execute: {_x_reason}")
            try:
                await client.report_messages(tid, [build_skill_source_message(
                    _bound_task, _bound_env, "env_conflict",
                    ok=False, reason=_x_reason)])
            except Exception as _rme:
                log.warning(f"task {tid}: skill source log report failed: {_rme}")
            try:
                _res.dispose()
            except Exception:
                pass
            return {"_error": f"[skill_mismatch] {_x_reason}", "_started": False}
        if not _bound_task and _bound_env:
            task = dict(task)
            task["skill"] = _bound_env
        _extra_dirs: list[str] = []
        try:
            from src.domains.runtime.engine.os_adapter import engine_skill_dirs as _esd
            _extra_dirs = _esd(_backend_for_engine(engine_name))
        except Exception as _ede:
            log.warning(f"task {tid}: engine skill dirs resolve failed: {_ede}")
        _mm = task.get("_skill_materialize_meta") or {}
        # Issue #6837：门禁与物化入口用的是同一个档位解析（载荷缺失时按 skill_id 回查），
        # 分开读会让同名跨档并存下的判定落回无档反查。
        _tier = _resolve_task_skill_tier(task)
        _verify_scope = _tier["scope"]
        _verify_owner = _tier["owner_id"]
        # 门禁优先消费写侧落盘事实：回退把技能落在 official 档时，绑定档目录本就不该
        # 存在；按绑定档判会把回退当 scope_mismatch，随后自愈又把官方内容复制进绑定档
        # （Issue #6837 F1 后果链）。载荷未声明回退名（旧任务）时按落盘事实补声明。
        _declared_fb = task.get("skill_fallback") or None
        from src.domains.runtime.engine.skill_materialize import (
            official_fallback_allowed)
        if not _declared_fb and _materialized_source_scope(task) not in ("", _verify_scope) \
                and official_fallback_allowed(_verify_scope):
            _declared_fb = {"skill_name": task.get("skill") or "", "skill_id": 0}
        # 一致性判定在「绑定未落盘」异常路径内含 time.sleep 有界等待（默认 3s，
        # GRAPE_SKILL_VERIFY_WAIT_SEC 上限 30s）；本协程跑在 worker 事件循环上，
        # 直接同步调用会让同循环任务的流式输出、心跳、日志整体停摆——等待交给线程。
        _sv = await asyncio.to_thread(
            verify_skill_execution_consistency,
            task.get("skill") or "", skill_dir, _declared_fb,
            extra_scan_dirs=_extra_dirs,
            skill_origin=str((env or {}).get("GRAPE_SKILL_ORIGIN") or ""),
            scope=_verify_scope, owner_id=_verify_owner)
        try:
            await client.report_messages(tid, [build_skill_source_message(
                _sv.get("bound", ""), _sv.get("actual", ""), _sv.get("source", ""),
                ok=_sv.get("ok", True), reason=_sv.get("reason", ""),
                source_info=_mm.get("source") or None,
                drift=_mm.get("drift") or None)])
        except Exception as _rme:
            log.warning(f"task {tid}: skill source log report failed: {_rme}")
        if not _sv.get("ok"):
            _healed = False
            _b = (task.get("skill") or "").strip()
            # 落点与判定同源（同一个 _verify_scope/_verify_owner）：门禁已在绑定档与
            # 声明的落盘档都不存在时才到这里，自愈不会覆盖另一档里已有的技能内容。
            # 官方包自愈只对 official 档或无档位旧载荷成立；user/repo 绑定档不得按名
            # 回填官方内容（Issue #6837）。
            if _b and skill_dir and official_fallback_allowed(_verify_scope):
                try:
                    from src.kernel.config import resolve_official_skill_path as _rosp_h
                    from src.domains.runtime.engine.skill_materialize import (
                        materialize_skill_dir_atomic as _msda_h)
                    _src_h = _rosp_h(_b)
                    if _src_h and os.path.isfile(_src_h):
                        _hok, _hr = _msda_h(skill_dir, _b, os.path.dirname(_src_h),
                                            scope=_verify_scope, owner_id=_verify_owner)
                        if _hok:
                            log.warning(f"[skill] task {tid}: bound skill '{_b}' was not materialised; "
                                        f"self-healed from {_src_h} into {skill_dir}")
                            _healed = True
                        else:
                            log.warning(f"[skill] task {tid}: self-heal failed for '{_b}': {_hr}")
                except Exception as _he:
                    log.warning(f"[skill] task {tid}: self-heal attempt raised: {_he}")
            _repull: dict = {}
            if not _healed and _b and skill_dir:
                _repull = await asyncio.to_thread(
                    _repull_bound_skill, task, skill_dir, tid, engine_name)
            if _healed or _repull.get("status") == "ok":
                _wait_retries = int(_sv.get("retries") or 0)
                _sv = await asyncio.to_thread(
                    verify_skill_execution_consistency,
                    task.get("skill") or "", skill_dir, _declared_fb,
                    extra_scan_dirs=_extra_dirs,
                    skill_origin=str((env or {}).get("GRAPE_SKILL_ORIGIN") or ""),
                    scope=_verify_scope, owner_id=_verify_owner)
                _sv["source"] = "rematerialized"
                _sv["retries"] = _wait_retries
                log.warning(f"[skill] task {tid}: bound skill '{_b}' re-materialised "
                            f"(source={_repull.get('source') or 'official'}); consistency "
                            f"re-checked -> ok={_sv.get('ok')}")
                try:
                    await client.report_messages(tid, [build_skill_source_message(
                        _sv.get("bound", ""), _sv.get("actual", ""), _sv.get("source", ""),
                        ok=_sv.get("ok", True), reason=_sv.get("reason", ""),
                        source_info=_mm.get("source") or None,
                        drift=_mm.get("drift") or None)])
                except Exception as _rme2:
                    log.warning(f"task {tid}: skill source log report failed: {_rme2}")
            if not _sv.get("ok"):
                _err = skill_mismatch_error(apply_repull_verdict(_sv, _repull))
                log.error(f"[skill] task {tid} refused to execute: {_err}")
                try:
                    _res.dispose()
                except Exception:
                    pass
                return {"_error": _err, "_started": False}
    except Exception as _sve:
        log.warning(f"task {tid}: skill consistency verify failed (degraded pass): {_sve}")
    return None


_msg_flush_retry_streak: dict[str, int] = {}


def _msg_flush_persist_after() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "3")))
    except (TypeError, ValueError):
        return 3


def _persist_failed_batch(tid: str, batch: list) -> int:
    import time as _time
    entries = []
    try:
        from src.domains.runtime.engine.message_report import truncate_message, build_msg_entry_id
        _ts = _time.time()
        for i, m in enumerate(batch):
            entries.append({"kind": "messages", "task_id": build_msg_entry_id(tid, _ts, i),
                            "task": tid, "message": truncate_message(m)})
        persisted = _report_queue().add_many(entries)
    except Exception as e:
        log.warning(f"task {tid} report batch persist failed: {e}")
        return 0
    if persisted >= len(batch):
        log.info(f"task {tid} report batch persisted for replay: {persisted} message(s)")
        return persisted
    log.warning(f"task {tid} report batch persist incomplete: {persisted}/{len(batch)} "
                f"message(s) durable, keeping batch in memory")
    return persisted


def _enqueue_blocked_placeholder(tid: str, placeholder: dict) -> bool:
    import time as _time
    from src.domains.runtime.engine.message_report import build_msg_entry_id
    try:
        ok = _report_queue().add({
            "kind": "messages",
            "task_id": build_msg_entry_id(tid, _time.time(), 0),
            "task": tid,
            "message": placeholder,
        })
    except Exception as e:
        log.warning(f"task {tid} waf placeholder enqueue failed: {e}")
        return False
    if ok:
        log.info(f"task {tid} waf placeholder persisted for replay")
    return bool(ok)


async def _flush_report_batch(client, tid: str, batch: list) -> str:
    from src.domains.runtime.engine.client import ReportBatchError, WafBlockedError
    from src.domains.runtime.engine.message_report import (
        build_waf_blocked_placeholder,
        degrade_failed_batch,
    )
    global _msg_flush_retry_streak
    try:
        _resp = await client.report_messages(tid, batch)
    except ReportBatchError as e:
        try:
            _degrade = await degrade_failed_batch(
                lambda msgs: client.report_messages(tid, msgs), tid, batch, e,
                enqueue=_report_queue().add)
            if _degrade.get("retry"):
                _ph = _degrade.get("placeholder")
                if _ph and _enqueue_blocked_placeholder(tid, _ph):
                    return "ok"
                _msg_flush_retry_streak[tid] = _msg_flush_retry_streak.get(tid, 0) + 1
                return "retry"
        except CredentialRevokedError:
            _msg_flush_retry_streak.pop(tid, None)
            raise
        except Exception as _de:
            log.warning(f"task {tid} report degrade failed: {_de}")
            if isinstance(e, WafBlockedError):
                if _enqueue_blocked_placeholder(
                        tid, build_waf_blocked_placeholder(batch, e, minimal=True)):
                    return "ok"
            elif await asyncio.to_thread(_persist_failed_batch, tid, batch) >= len(batch):
                return "ok"
            _msg_flush_retry_streak[tid] = _msg_flush_retry_streak.get(tid, 0) + 1
            return "retry"
        _msg_flush_retry_streak.pop(tid, None)
        return "ok"
    except CredentialRevokedError:
        _msg_flush_retry_streak.pop(tid, None)
        raise
    if _resp is None:
        _msg_flush_retry_streak.pop(tid, None)
        return "terminal"
    if isinstance(_resp, dict) and _resp.get("status") == "ok":
        _seq_end = _resp.get("seq_end")
        if _seq_end is not None:
            log.info(f"task {tid} messages acknowledged: count={len(batch)} "
                     f"seq_range={_resp.get('seq_start')}..{_seq_end}")
        _msg_flush_retry_streak.pop(tid, None)
        return "ok"
    _streak = _msg_flush_retry_streak.get(tid, 0) + 1
    _persist_after = _msg_flush_persist_after()
    if _streak >= _persist_after:
        if await asyncio.to_thread(_persist_failed_batch, tid, batch) >= len(batch):
            _msg_flush_retry_streak.pop(tid, None)
            return "ok"
        _msg_flush_retry_streak[tid] = _streak
        return "retry"
    _msg_flush_retry_streak[tid] = _streak
    log.warning(f"task {tid} report batch network error (streak={_streak}/"
                f"{_persist_after}), keeping batch for retry")
    return "retry"


def _abort_usage_collector(task) -> None:
    if not isinstance(task, dict):
        return
    _col = task.pop("__usage_col__", None)
    if _col is None:
        return
    try:
        _col.abort()
    except Exception as _ue:
        log.warning(f"task {task.get('id', '')}: usage collector abort failed: {_ue}")


def _abort_task_terminal(task, engine_name, env, res, started: bool, reason: str) -> dict:
    tid = task.get("id", "")
    log.warning(f"task {tid} report_messages returned None (task terminated?), aborting: {reason}")
    record_task_term_cause(tid, "user_cancel", f"server terminal (410), {reason}")
    _abort_usage_collector(task)
    _kill_stale_engine(task, _backend_for_engine(engine_name))
    res.dispose()
    _cleanup_task_workdir(task, env)
    return {"_error": f"task terminated by server (aborted {reason})", "_started": started}


def _task_span(task: dict, engine_name: str = ""):
    try:
        from opentelemetry import trace as _otel_trace
        _tracer = _otel_trace.get_tracer("grape.agent")
        return _tracer.start_as_current_span(
            f"agent.task.{task.get('agent_type') or 'unknown'}",
            attributes={
                "grape.repo_key": str(task.get("repo_key") or ""),
                "grape.issue_id": str(task.get("issue_id") or ""),
                "grape.event_seq": str(task.get("event_seq") or ""),
                "grape.task_id": str(task.get("id") or ""),
                "grape.engine": engine_name or "",
            },
        )
    except Exception:
        import contextlib
        return contextlib.nullcontext()


async def _execute_task(client, task, engine_name: str = ""):
    """执行单个任务的外层包装：把 repo / issue / seq 绑进日志上下文。

    绑定后，任务执行期间的所有日志行都会带上 repo_key / issue_id / seq 三个字段，
    Grafana(Loki) 可以直接按仓库名、Issue 号或事件 seq 过滤排障。

    Issue #6492：task_id / runtime_id 一并绑定——worker 侧 WARNING/ERROR 行经
    _WorkerLogHandler → 心跳 log_lines 落 obs_log 时逐行带出归属键，`obs logs
    --task_id` 下钻不再恒空。runtime_id 取 task 行值（claim 响应携带）。
    """
    _seq = task.get("event_seq")
    try:
        _rid = int(task.get("runtime_id") or 0)
    except (TypeError, ValueError):
        _rid = 0
    with log_context(
        repo_key=task.get("repo_key") or "",
        issue_id=task.get("issue_id") or "",
        seq="" if _seq is None else _seq,
        user_id=task.get("user_id") if task.get("user_id") is not None else None,
        task_id=task.get("id") or "",
        runtime_id=_rid,
    ):
        with _task_span(task, engine_name):
            try:
                return await _execute_task_impl(client, task, engine_name)
            finally:
                _abort_usage_collector(task)


def platform_card_block_result(tid: str, repo_key: str, exc) -> dict:
    code = getattr(exc, "code", "platform_not_registered")
    log.error(f"task {tid} blocked by platform card: code={code} "
              f"repo_key={repo_key or ''} err={exc}")
    return {"_error": f"{code}: {exc}", "_started": False}


def credential_block_result(tid: str, repo_key: str, token_result=None,
                            failure_scene=None) -> "dict | None":
    from src.domains.runtime.engine import repogit

    reason = repogit.worktree_credential_error(repo_key, token_result=token_result,
                                               failure_scene=failure_scene)
    if not reason:
        return None
    log.error(f"task {tid} blocked by credential: {reason} repo_key={repo_key or ''}")
    return {"_error": reason, "_started": False}


def worktree_block_result(tid: str, repo_key: str, issue_num=None,
                          agent_type: str = "") -> "dict | None":
    from src.domains.runtime.engine import repogit
    from src.kernel.token_resolver import resolve_exec_token

    token_result = resolve_exec_token(repo_key)
    scene = repogit.worktree_last_failure(repo_key, issue_num=issue_num,
                                          agent_type=agent_type)
    cred = credential_block_result(tid, repo_key, token_result=token_result,
                                   failure_scene=scene)
    if cred:
        return cred
    reason = repogit.worktree_failure_error(repo_key, issue_num=issue_num,
                                            agent_type=agent_type,
                                            token_result=token_result,
                                            failure_scene=scene)
    if not reason:
        return None
    log.error(f"task {tid} blocked by worktree failure: {reason} repo_key={repo_key or ''}")
    return {"_error": reason, "_started": False}


def _backfill_task_event_type(task: dict) -> bool:
    if (task.get("event_type") or "").strip():
        return False
    seq = task.get("event_seq") or 0
    if not seq:
        return False
    from src.domains.runtime.event_store import resolve_event_type_for_seq
    value, hit = resolve_event_type_for_seq(
        seq, context=f"task {task.get('id') or ''}: event_type backfill")
    if not hit:
        log.info(f"task {task.get('id') or ''}: event_type empty and events seq={seq} has "
                 f"no event_type; keep empty (degraded env)")
        return False
    task["event_type"] = value
    log.info(f"task {task.get('id') or ''}: event_type backfilled from events seq={seq} "
             f"-> {value} (was empty)")
    return True


async def _refresh_session_token_before_execution(client, tid: str, task: dict,
                                                   env: dict,
                                                   fresh_env: dict | None = None,
                                                   fresh_fetch_ok: bool = True) -> dict:
    if not session_token_preflight_required(env, task.get("event_seq") or 0):
        return preflight_acp_session_token(env)
    if not (task.get("repo_key") and task.get("agent_type")):
        return preflight_acp_session_token(env)
    if fresh_env is not None and fresh_fetch_ok:
        fresh_token = str(fresh_env.get("GRAPE_SESSION_TOKEN") or "").strip()
        if not fresh_token:
            env.pop("GRAPE_SESSION_TOKEN", None)
    result = preflight_acp_session_token(env)
    for attempt in range(SESSION_TOKEN_PREFLIGHT_RETRIES):
        if result.get("ok"):
            break
        await asyncio.sleep(SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS)
        fresh = {}
        try:
            fetch = getattr(client, "get_task_env_with_extra", None)
            if fetch is not None:
                fresh, _included, _plain = await fetch(tid)
            else:
                fresh = await client.get_task_env(tid)
        except Exception as exc:
            log.warning(f"task {tid}: session token refresh attempt {attempt + 1} "
                        f"failed: {type(exc).__name__}")
            continue
        token = ""
        if isinstance(fresh, dict):
            token = str(fresh.get("GRAPE_SESSION_TOKEN") or "").strip()
        if token:
            env["GRAPE_SESSION_TOKEN"] = token
            if isinstance(task.get("env_extra"), dict):
                task["env_extra"]["GRAPE_SESSION_TOKEN"] = token
        result = preflight_acp_session_token(env)
    if not result.get("ok"):
        env.pop("GRAPE_SESSION_TOKEN", None)
        env.pop("GRAPE_AUTH_FILE", None)
        log.warning(f"task {tid}: session token preflight still failing after refresh "
                    f"retries: status={result.get('status')}; token channels cleared")
    return result


class _WorkerWorkspace:
    def __init__(self):
        self._lock = _threading.Lock()
        self._users = 1
        self.release = None

    def close(self):
        with self._lock:
            self._users -= 1
            last = self._users == 0
        if last and self.release:
            self.release()

    def wrap(self, fn):
        def call(*args, **kwargs):
            with self._lock:
                if not self._users:
                    return
                self._users += 1
            try:
                return fn(*args, **kwargs)
            finally:
                self.close()
        return call


def _with_worker_workspace(fn):
    @functools.wraps(fn)
    async def scoped(*args, **kwargs):
        with contextlib.closing(_WorkerWorkspace()) as workspace:
            return await fn(*args, **kwargs, workspace=workspace)
    return scoped


class WorkspacePreflightError(RuntimeError):
    """Structured workspace path/permission error raised before launching an engine."""

    def __init__(self, error_type: str, path: str, reason: str, original_error: Exception | None = None):
        self.error_type = error_type
        self.path = path
        self.reason = reason
        self.original_error = original_error
        orig = f" ({type(original_error).__name__}: {original_error})" if original_error else ""
        super().__init__(f"[{error_type}] workspace={path}: {reason}{orig}")

    def to_dict(self) -> dict:
        return {
            "error_type": self.error_type,
            "workspace": self.path,
            "reason": self.reason,
            "original_error": f"{type(self.original_error).__name__}: {self.original_error}"
            if self.original_error else "",
        }


def preflight_task_workspace(cwd: str, skill_dir: str = "") -> None:
    """Verify task cwd exists and is writable (and skill_dir/SKILL.md is readable if present)."""
    if not cwd:
        raise WorkspacePreflightError("workspace_path", "", "empty task cwd")
    try:
        os.makedirs(cwd, exist_ok=True)
    except PermissionError as exc:
        raise WorkspacePreflightError("workspace_permission", cwd, "cannot create workspace directory", exc) from exc
    except OSError as exc:
        raise WorkspacePreflightError("workspace_path", cwd, "cannot create workspace directory", exc) from exc
    if not os.path.isdir(cwd):
        raise WorkspacePreflightError("workspace_path", cwd, "workspace path is not a directory")
    if not os.access(cwd, os.W_OK | os.X_OK):
        raise WorkspacePreflightError("workspace_permission", cwd, "workspace directory is not writable")
    if skill_dir:
        skill_md = os.path.join(skill_dir, "SKILL.md")
        if os.path.exists(skill_md) and not os.access(skill_md, os.R_OK):
            raise WorkspacePreflightError("workspace_permission", skill_md, "SKILL.md is not readable")


@_with_worker_workspace
async def _execute_task_impl(client, task, engine_name: str = "", *, workspace):
    import os as _os
    tid = task.get("id", "")
    try:
        _backfill_task_event_type(task)
    except Exception as _bf_e:
        log.warning(f"task {tid}: event_type backfill skipped: {_bf_e}")
    from src.domains.runtime.engine import repogit as _repogit_cwd
    cwd, _cwd_src = _repogit_cwd.resolve_task_cwd(
        task.get("repo_key") or "", task.get("agent_type") or "",
        task.get("issue_id") or "", task.get("cwd") or "", remap=_remap_cwd)
    if _cwd_src != "task":
        log.warning(f"task {tid}: cwd derived from {_cwd_src} "
                    f"(repo={(task.get('repo_key') or '') or '-'}) -> {cwd}")
    task["cwd"] = cwd
    try:
        _sweep_orphans_bg(cwd, f"task-start-{tid}")
    except Exception:
        pass
    try:
        from src.domains.runtime.agents.executor import note_task_active
        note_task_active(tid, cwd)
    except Exception as _mne:
        log.warning(f"note_task_active({tid}) failed: {_mne}")
    _engine_tag = f"|engine:{engine_name}" if engine_name else ""

    _exec_span = None
    try:
        from src.kernel.otel import start_task_span
        _exec_span, _ = start_task_span(f"task {tid} execute {engine_name or ''}", {
            "task_id": tid, "engine": engine_name, "agent_type": task.get("agent_type", ""),
            "skill": task.get("skill", ""), "repo_key": task.get("repo_key", ""),
            "attempts": task.get("attempts", 0),
        }, trace_context=task.get("trace_context") or "")
        if _exec_span is not None:
            task["__exec_span__"] = _exec_span
    except Exception:
        _exec_span = None

    from src.domains.runtime.engine.usage_collect import UsageCollector
    _usage_col = UsageCollector(_backend_for_engine(engine_name), cwd=cwd)
    task["__usage_col__"] = _usage_col
    try:
        _usage_col.start()
    except Exception as _ue:
        log.warning(f"usage collector start failed task={tid}: {_ue}")

    from src.domains.runtime.engine.resource_stack import TaskResourceStack
    _res = TaskResourceStack(task_id=tid, cwd=cwd)
    from src.domains.runtime.engine.checkpoint import TaskCheckpoint
    _ckpt = TaskCheckpoint(tid, attempt=task.get("attempts") or 0)
    _progress_counts = {"step": 0, "tool": 0}
    try:
        from src.domains.runtime.engine.timeout_policy import build_progress_snapshot

        def _progress_provider(_ckpt=_ckpt, _cwd=cwd, _counts=_progress_counts):
            return build_progress_snapshot(
                _cwd, _ckpt.recent_text(), _counts["step"], _counts["tool"],
                attempt=_ckpt.attempt)

        _ckpt.set_snapshot_provider(_progress_provider)
    except Exception as _spe:
        log.warning(f"task {tid}: progress snapshot provider skipped: {_spe}")
    _res.track_checkpoint(_ckpt)
    for pat in [
        "/tmp/tf-deploy-*", "/tmp/tf-sys-xhy*", "/tmp/blog-build-*",
        "/tmp/blog-deploy*", "/tmp/blog-gen*", "/tmp/blog-publish-*",
        "/tmp/blog-sys-*.tar.gz", "/tmp/ptmpl_*", "/tmp/tf-state-backup.json",
        "/tmp/inventory_state.json", "/tmp/inventory*.json", "/tmp/.*.so",
        "/tmp/hermes-acp-*", "/tmp/hermes-iso-*", "/tmp/hermes-results",
        "/tmp/hermes-sandbox-*", "/tmp/hermes-snap-*", "/tmp/tirith-install-*",
        os.path.expanduser("~/.cache/hermes-iso-*"),
    ]:
        _res.track_tmp_pattern(pat)

    try:
        preflight_task_workspace(cwd)
    except WorkspacePreflightError as _wpe:
        log.error(f"task {tid}: workspace preflight failed: {_wpe}")
        _res.dispose()
        return {
            "_error": str(_wpe),
            "_started": False,
            "error_type": _wpe.error_type,
            "workspace_error": _wpe.to_dict(),
        }

    from src.domains.runtime.engine.dependency_check import validate_task_dependencies, DependencyError
    try:
        validate_task_dependencies(task, engine_name)
    except DependencyError as _de:
        _res.dispose()
        return {"_error": str(_de), "_started": False}

    from src.domains.runtime.engine.context_compaction import should_compact, compact_messages

    env = {}
    _fresh_env = {}
    _fresh_fetch_ok = True
    _claim_env_extra_error = str(task.get("env_extra_error") or "")
    _env_snapshot_present = bool(task.get("env_extra")) or bool(_claim_env_extra_error)
    _snapshot_ok = False
    _snapshot_status = ""
    _ee_plain = {}
    _env_extra_included = False
    try:
        _get_extra = getattr(client, "get_task_env_with_extra", None)
        if _get_extra is not None:
            _fresh_env, _env_extra_included, _ee_plain = await _get_extra(tid)
        else:
            _fresh_env, _env_extra_included, _ee_plain = await client.get_task_env(tid), False, {}
        _fresh_env = _fresh_env or {}
        _ee_plain = _ee_plain if isinstance(_ee_plain, dict) else {}
        if _fresh_env:
            env.update(_fresh_env)
    except Exception:
        _fresh_env, _fresh_fetch_ok, _env_extra_included, _ee_plain = {}, False, False, {}
    from src.domains.runtime.engine.env_extra_security import use_api_env_snapshot
    _api_snap, _use_api_snap = use_api_env_snapshot(_env_extra_included, _ee_plain)
    if _use_api_snap:
        _snap = dict(_api_snap)
        _snap.update(env)
        env = _snap
        task["env_extra"] = dict(_api_snap)
        task.pop("env_extra_error", None)
        _snapshot_ok = True
    elif _env_snapshot_present:
        if _claim_env_extra_error and not task.get("env_extra"):
            _snapshot_status = f"claim:{_claim_env_extra_error}"
        else:
            try:
                from src.domains.runtime.engine.env_extra_security import resolve_env_extra_snapshot
                _local_env, _local_ok, _snapshot_status = resolve_env_extra_snapshot(
                    task.get("env_extra"), task_id=str(task.get("id") or tid),
                    credential_id=task.get("credential_id"))
                if _local_ok:
                    _local_env.update(env)
                    env = _local_env
                    _snapshot_ok = True
            except Exception as _se:
                _snapshot_status = f"resolve_error:{type(_se).__name__}"
    if _env_snapshot_present and not _snapshot_ok:
        try:
            _res.dispose()
        except Exception:
            pass
        _why = (f"claim 出口解密失败（env_extra_error={_claim_env_extra_error}）"
                if _claim_env_extra_error else "本地解密失败")
        _msg = (f"任务 env 无法获取：/env 未返回可用的 env_extra_plain，且{_why}"
                f"（status={_snapshot_status or 'unknown'}）。"
                f"请升级服务端到返回 env_extra_plain 的版本，或检查 claim/worker 侧凭据密钥"
                f"（credential_keys）；task={tid}")
        log.error(_msg)
        return {"_error": _msg, "_started": False}
    try:
        from src.domains.runtime.engine.cli_env_guard import sanitize_task_env as _sanitize_task_env
        _sanitize_task_env(env)
    except Exception as e:
        log.warning(f"task {tid} python env sanitize skipped: {e}")
    # Issue #4758：任务 env 仅带 GRAPE_AUTH_FILE 时归一导出 GRAPE_SESSION_TOKEN。
    # 显式 token 优先；文件异常只留痕不判死任务（worker 启动脚本侧才严格非零退出）。
    try:
        from src.domains.runtime.engine.session_token_env import normalize_session_token_env as _norm_token
        _norm_token(env, source=f"task {tid} env", cwd=cwd,
                    task_id=str(tid))
    except Exception as e:
        log.warning(f"task {tid} session token normalize skipped: {e}")
    try:
        await _refresh_session_token_before_execution(
            client, tid, task, env, _fresh_env, _fresh_fetch_ok)
    except Exception as _tk_pf_err:
        log.warning(f"task {tid} session token preflight refresh failed: {_tk_pf_err}")
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        _policy = _tp.apply_policy_env(env, task=task)
    except Exception as _pe:
        _policy = None
        log.warning(f"task {tid}: timeout policy inject skipped: {_pe}")
    if _policy is None:
        _ag_silent = _AGENT_SILENT_TIMEOUTS.get((task.get("agent_type") or "").lower())
        if _ag_silent:
            env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            env.setdefault("HERMES_SILENT_TIMEOUT", str(_ag_silent))
            env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(_ag_silent))
    _rts = os.environ.get("RUNTIME_SERVER_URL", "") or ""
    _is_local_worker = ("localhost" in _rts) or ("127.0.0.1" in _rts) or _rts.startswith("127.")
    _local_base = ""
    _old_server_url = task.get("server_url") or ""
    _business_loop = (("127.0.0.1" in (env.get("GRAPE_SERVER_URL") or ""))
                      or ("localhost" in (env.get("GRAPE_SERVER_URL") or "")))
    from src.kernel.prompt_builder import (
        is_task_business_base_degraded as _is_biz_degraded,
        recover_degraded_business_base as _recover_biz,
    )
    if _is_biz_degraded(env):
        try:
            _recovered = _recover_biz(env, _old_server_url, _rts)
            if _recovered:
                log.info(f"task {tid}: degraded business base recovered on worker -> {_recovered}")
        except Exception as _rbe:
            log.warning(f"task {tid}: degraded business base recovery skipped: {_rbe}")
    if _is_local_worker or _business_loop or _worker_server_url_reachable(_rts, _old_server_url):
        _local_base = _rts.rstrip("/") if _rts else "http://127.0.0.1:3000"
        if _local_base.startswith("https://"):
            pass
        elif _local_base.startswith("http://") and (
            "localhost" in _local_base or _local_base.split("://", 1)[1].startswith(("127.", "localhost"))
        ):
            if ":" not in _local_base.split("://", 1)[1]:
                _local_base = _local_base + ":3000"
        _apply_local_worker_base_override(env, task, _local_base)
        log.info(f"local worker: override RUNTIME_SERVER_URL/server_url -> {_local_base}")
    from src.kernel.service_diagnostics import SERVICE_BASE_ENV_KEYS as _svc_keys
    _missing_svc_bases = [k for k in _svc_keys.values()
                          if not (env.get(k) or "").strip()]
    if _missing_svc_bases:
        log.warning(
            "task %s missing service base env: %s; server dispatch should inject "
            "GRAPE_VCS_BASE_URL / GRAPE_ISSUE_BASE_URL / GRAPE_A2A_BASE_URL "
            "(worker env refresh covers historical snapshots)", tid, ",".join(_missing_svc_bases))
    # git worktree 前置（coding/qa/sre，X 工作模型）：必须先建 worktree 再落地技能，
    # 否则 cwd 被 .skills 物化占住（目录存在但无 .git）会导致 `git worktree add` 报
    # "already exists"，coding agent 拿不到 git 基线后自行在项目根外建 worktree → 权限卡死。
    # 见 coding-worktree-skill-collision.md §4.1（方案 A）。
    # P2（vcs-env-token-boundary-audit）：不再把 GIT_ASKPASS 注入 agent env——git 操作走 `grape git`。
    # 基线分叉/不可达 → WorkspaceBaselineError 在此显式阻断（不静默复用错基线），
    # 返回 _error 由 _wrap 上报 failed，任务**不进入** Agent 执行。
    # engine 会话启动前登记——同 task 已有活跃会话先收敛，失败则拒绝启动。
    _engine_session_id = ""
    if tid:
        try:
            from src.domains.runtime.engine import engine_session as _es_start
            _sess_res = _es_start.start_session_for_task(
                tid, runtime_id=int(task.get("runtime_id") or 0),
                runtime_session_id=str(task.get("runtime_session_id") or ""),
                cwd=cwd)
        except Exception as _sess_e:
            _sess_res = {"ok": False, "reason": "session_register_failed",
                         "detail": f"{type(_sess_e).__name__}: {_sess_e}"[:200]}
        if not (_sess_res or {}).get("ok"):
            _sess_reason = (_sess_res or {}).get("reason") or "old_session_active"
            _sess_detail = str((_sess_res or {}).get("detail") or "")
            _sess_msg = (f"[engine_session_conflict] task {tid} 会话启动被拒绝：{_sess_reason}"
                         + (f" ({_sess_detail})" if _sess_detail else ""))
            log.error(_sess_msg)
            try:
                _res.dispose()
            except Exception:
                pass
            from src.domains.runtime.agents.failure_info import (
                session_start_failure_entry_for_reason)
            _sess_entry = session_start_failure_entry_for_reason(
                _sess_reason, _sess_msg)
            return {"_error": _sess_entry["message"],
                    "_error_code": _sess_entry["error_code"],
                    "_started": False, "diagnostics": [_sess_entry]}
        _engine_session_id = str((_sess_res or {}).get("session_id") or "")
        if _engine_session_id:
            env["GRAPE_ENGINE_SESSION_ID"] = _engine_session_id
            task["_engine_session_id"] = _engine_session_id
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError as _WsBaselineError
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError as _PlatformCardMissing
    from src.domains.runtime.engine import repogit
    _wt_repo_key = task.get("repo_key") or ""
    _wt_agent = task.get("agent_type") or ""
    _wt_wanted = False
    _wt = ""
    _ws_identity: dict = {}
    _num = 0
    _is_inspector = False
    _delivery_info: dict = {}
    _wb_early_block = {}
    if _wt_agent.strip().lower() == "coding" and \
            not str(env.get("GRAPE_WORK_BRANCH") or "").strip():
        try:
            from src.domains.runtime.agents import executor as _agents_executor
            _ag_label = f"[Agent:{_wt_agent}|repo:{_wt_repo_key or '-'}|engine:{engine_name or '-'}] "
            _early_et = str(task.get("event_type") or "")
            _early_backend = _backend_for_engine(engine_name) or ""
            _agents_executor._apply_runtime_env_contract(
                env, event_type=_early_et, account=task.get("account") or "",
                repo_key=_wt_repo_key, label=_ag_label,
                backend_name=_early_backend,
                event_seq=task.get("event_seq") or 0)
            _wb_early_block = _agents_executor._work_branch_missing_block_payload(
                env, label=_ag_label, backend_name=_early_backend,
                event_type=_early_et, event_seq=task.get("event_seq") or 0,
                repo_key=_wt_repo_key) or {}
        except Exception as _wb_check_e:
            log.warning(f"task {tid}: work branch contract check failed: {_wb_check_e}")
    if _wb_early_block:
        _wb_msg = str(_wb_early_block.get("text") or "")
        log.error(f"task {tid} {_wb_msg}")
        _res.dispose()
        return {"_error": _wb_msg, "_error_code": "WORK_BRANCH_MISSING",
                "_started": False,
                "errors": _wb_early_block.get("errors") or [],
                "error_frames": _wb_early_block.get("error_frames") or []}
    try:
        _num = repogit.issue_num_from(task.get("issue_id") or "")
        _wt_wanted = bool(repogit.is_git_agent(task.get("agent_type") or "") and _num)
        if _wt_wanted:
            _wb = env.get("GRAPE_WORK_BRANCH", "")
            _is_inspector = repogit.is_inspector_agent(_wt_agent)
            _delivery_ctx = bool(_is_inspector or _wt_agent == "coding")
            _wt = repogit.ensure_issue_worktree(
                task.get("repo_key") or "", task.get("agent_type") or "",
                _num, token=_get_task_token(task),
                work_branch=_wb, task_id=tid,
                pr_number=env.get("PR_NUMBER", ""),
                strict_override=env.get("GRAPE_WORKSPACE_STRICT"),
                delivery_branch=f"feat/issue-{_num}" if _is_inspector else "",
                delivery_info=_delivery_info if _delivery_ctx else None,
                delivery_sha=(env.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
if (_delivery_ctx or env.get("PR_NUMBER")) else "",
                delivery_ref=(env.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                if (_delivery_ctx or env.get("PR_NUMBER")) else "",
                author_pr_head=bool(_wt_agent == "coding" and env.get("PR_NUMBER", "")),
                no_progress_task={"repo_key": task.get("repo_key") or "",
                                  "skill": task.get("skill") or "",
                                  "env_extra": env},
                event_seq=task.get("event_seq"),
                session_id=_engine_session_id)
            # 建树成功后会话 cwd 收敛到该 worktree——后续 .skills/
            # .project-info 物化、git 操作与 GRAPE_GIT_DIR 必须同源，否则「工作区建好了、
            # 会话却还在别的目录」会再次复现本单现场。
            if _wt and os.path.abspath(_wt) != os.path.abspath(cwd):
                log.warning(f"task {tid}: rebind session cwd to issue worktree "
                            f"{cwd} -> {_wt} (repo={_wt_repo_key or '-'})")
                cwd = _wt
                task["cwd"] = cwd
                for _obj in (_res, _usage_col):
                    try:
                        _obj.cwd = cwd
                    except Exception:
                        pass
            if _wt:
                try:
                    _ag = repogit.ensure_agents_md_present(
                        cwd, source_dirs=(repogit.repo_base_dir(_wt_repo_key),),
                        token=_get_task_token(task))
                    if _ag.get("restored"):
                        log.info(f"task {tid}: restored AGENTS.md at claim/execution side "
                                 f"(source={_ag.get('source') or '-'})")
                    elif _ag.get("base_has") and not _ag.get("present"):
                        log.warning(f"task {tid}: AGENTS.md missing and restore failed: "
                                    f"{_ag.get('detail') or '-'}")
                except Exception as _ag_e:
                    log.warning(f"task {tid}: AGENTS.md claim-side repair failed: {_ag_e}")
            if _wt and _num:
                try:
                    _prh = repogit.read_workspace_pr_head(_wt)
                    if _prh.get("sha"):
                        env.setdefault("GRAPE_PR_HEAD_SHA", _prh["sha"])
                        env.setdefault("GRAPE_PR_HEAD_REF", _prh["ref"])
                        env.setdefault("GRAPE_REVIEW_HEAD_SHA", _prh["sha"])
                        env.setdefault("GRAPE_REVIEW_HEAD_REF", _prh["ref"])
                    if _prh.get("head_check"):
                        env.setdefault("GRAPE_PR_HEAD_ALIGNED",
                                       "1" if _prh["head_check"] == "verified" else "0")
                    if _prh.get("hint"):
                        env.setdefault("GRAPE_PR_HEAD_HINT", _prh["hint"])
                except Exception as _prh_e:
                    log.debug(f"task {tid}: pr head env inject failed: {_prh_e}")
            if _wt:
                try:
                    _ws_identity = repogit.read_workspace_identity(_wt)
                    if not _ws_identity:
                        log.warning(f"task {tid}: workspace identity marker missing at {_wt}")
                except Exception as _wi_e:
                    log.warning(f"task {tid}: workspace identity read failed: {_wi_e}")
            if not _wt:
                _blocked = worktree_block_result(
                    tid, task.get("repo_key") or "", issue_num=_num,
                    agent_type=task.get("agent_type") or "")
                if _blocked:
                    _res.dispose()
                    return _blocked
                _wt_code = repogit.worktree_failure_code(
                    task.get("repo_key") or "", issue_num=_num,
                    agent_type=task.get("agent_type") or "")
                _wt_msg = (f"[workspace_unavailable] Issue #{_num} "
                           f"{task.get('agent_type') or ''} 工作区不可用：git worktree 创建失败；"
                           f"任务置 failed，不以只读 completed 收尾")
                if _wt_code:
                    _wt_msg += f"；error_code={_wt_code}"
                log.error(f"task {tid} {_wt_msg}")
                _res.dispose()
                return {"_error": _wt_msg, "_error_code": _wt_code or "",
                        "_started": False}
            try:
                from src.domains.runtime.engine.commit_binding import (
                    record_commit_binding_from_workspace,
                )
                record_commit_binding_from_workspace(
                    task_id=tid,
                    repo_key=task.get("repo_key") or "",
                    workspace_dir=_wt,
                    base_ref=_wb,
                    token=_get_task_token(task),
                    expected_old_sha=None)
            except Exception as _cb_e:
                log.warning(f"task {tid}: record commit binding failed: {_cb_e}")
            if _is_inspector:
                try:
                    env.update(_build_qa_delivery_env(
                        env, task.get("repo_key") or "", _num, _wt,
                        token=_get_task_token(task), delivery_info=_delivery_info,
                        task_id=tid))
                except Exception as e:
                    log.error(f"task {tid} build QA delivery env failed: {e} "
                              f"(metric={QA_DELIVERY_ENV_BUILD_FAILED_METRIC}, "
                              f"issue=#{_num}, agent={_wt_agent})")
                    record_qa_delivery_env_build_failed(_wt_agent)
                from src.domains.runtime.engine.review_anchor import sync_env_anchor_logged
                sync_env_anchor_logged(env, _delivery_info,
                                       log_prefix=f"task {tid} issue=#{_num} ")
    except _WsBaselineError as _wb_err:
        log.error(f"task {tid} blocked by workspace baseline guard: {_wb_err} "
                  f"fields={_wb_err.to_dict()}")
        from src.domains.runtime.engine.review_anchor import post_fallback_for_exception
        post_fallback_for_exception(
            _wb_err, _wt_repo_key, pr_number=env.get("PR_NUMBER", ""),
            token=_get_task_token(task), agent_type=_wt_agent or "qa",
            log_prefix=f"task {tid} ")
        _res.dispose()
        return {"_error": str(_wb_err), "_started": False}
    except _PlatformCardMissing as _pc_err:
        _res.dispose()
        return platform_card_block_result(tid, task.get("repo_key") or "", _pc_err)
    except Exception as e:
        log.error(f"git worktree ensure failed: {e}")
        if repogit.is_git_agent(_wt_agent):
            _blocked = worktree_block_result(tid, _wt_repo_key, issue_num=_num,
                                             agent_type=_wt_agent)
            if not _blocked:
                _blocked = {"_error": f"worktree_failed: {e}", "_started": False}
            _res.dispose()
            return _blocked
        if _wt_wanted:
            _wt_msg = (f"[workspace_unavailable] Issue #{_num} "
                       f"{task.get('agent_type') or ''} 工作区不可用：{str(e)[:300]}；"
                       f"任务置 failed，不以只读 completed 收尾")
            log.error(f"task {tid} {_wt_msg}")
            _res.dispose()
            return {"_error": _wt_msg, "_started": False}
        log.warning(f"git worktree ensure failed: {e}")
    try:
        from src.domains.runtime.engine.session_tmpdir import (
            SessionTmpdirFallbackError, ensure_session_tmpdir, verify_session_tmpdir)
        if engine_name:
            env.setdefault("GRAPE_ENGINE_NAME", engine_name)
        ensure_session_tmpdir(env, tid, workspace=cwd)
        verify_session_tmpdir(env, workspace=cwd)
    except SessionTmpdirFallbackError as _tmp_e:
        _tmp_msg = f"[session_tmpdir_unavailable] task {tid} 任务临时目录不可用：{_tmp_e}"
        log.error(_tmp_msg)
        _res.dispose()
        return {"_error": _tmp_msg, "_started": False}
    except Exception as _tmp_e:
        log.warning(f"task {tid}: ensure session tmpdir failed: {_tmp_e}")
    _target_worktrees = []
    try:
        _targets = repogit.target_linked_repos_from_env(env)
        if _targets:
            _target_block, _target_worktrees = repogit.target_repo_writable_block(
                _targets, _wt_agent, _num, env=env, task_id=tid,
                pr_number=env.get("PR_NUMBER", ""))
            if _target_block:
                log.error(f"task {tid} blocked by target repo preflight: "
                           f"{_target_block.get('_error') or ''}")
                _res.dispose()
                return _target_block
            if _target_worktrees:
                env["GRAPE_LINKED_WORKTREES"] = json.dumps(
                    [{"repo_key": item["repo_key"], "branch": item.get("branch") or "",
                      "dir": item["worktree_dir"]} for item in _target_worktrees],
                    ensure_ascii=False)
    except Exception as e:
        log.error(f"task {tid} target repo preflight failed: {e}")
        _res.dispose()
        return {"_error": f"[target_repo_unresolved] 目标实现仓库声明解析失败：{e}",
                "_started": False}
    try:
        _bind_block = repogit.repo_session_mismatch_block(
            cwd, _wt_repo_key, _wt_agent, _num)
        if _bind_block:
            log.error(f"task {tid} blocked by repo session mismatch: "
                      f"{_bind_block.get('_error') or ''}")
            _res.dispose()
            return _bind_block
    except Exception as _bind_e:
        log.warning(f"task {tid} repo session binding guard failed: {_bind_e}")
    try:
        from src.domains.runtime.engine import repogit
        _linked_repos_env = env.get("GRAPE_LINKED_REPOS", "")
        if _linked_repos_env and task.get("agent_type") in ("coding", "sre", "qa"):
            import json as _json_lr
            _linked_repos_list = _json_lr.loads(_linked_repos_env) if _linked_repos_env else []
            if _linked_repos_list:
                _num_lr = repogit.issue_num_from(task.get("issue_id") or "")
                _wt_list = repogit.ensure_linked_repo_worktrees(
                    _linked_repos_list, task.get("agent_type", ""), _num_lr,
                    token=_get_task_token(task), env=env, task_id=tid,
                    pr_number=env.get("PR_NUMBER", ""))
                if _wt_list:
                    env["GRAPE_LINKED_WORKTREES"] = repogit.linked_worktrees_env_value(
                        _wt_list, _target_worktrees)
                    log.info(f"linked repos: {len(_wt_list)} worktrees initialized for issue={_num_lr} agent={task.get('agent_type','')}")
    except Exception as e:
        log.error(f"task {tid} linked repos worktree init failed: "
                  f"code=LINKED_WORKTREES_INJECT_FAILED repo_key={task.get('repo_key','')} "
                  f"agent_type={task.get('agent_type','')} "
                  f"issue_number={task.get('issue_id') or ''} reason={e}")
        from src.domains.runtime.engine.transient_retry import record_linked_worktrees_inject_failed
        record_linked_worktrees_inject_failed(
            tid, task.get("repo_key", ""), task.get("agent_type", ""), e,
            issue_number=task.get("issue_id") or "")
    skill_dir = _os.path.join(cwd, ".skills")
    # 工位是 git 工作树且 `.skills` 会被跟踪时改道运行时旁路目录，
    # 物化不再污染工作区；后续写入、DEVOPS_SKILLS_DIR 与 {{SKILL_DIR}} 同用此值。
    # 裁决含只读 git 子进程，放线程池执行（不在事件循环内同步跑 git）；裁决失败
    # 已在 resolve_skill_dir 内降级为原目标并记 WARNING。
    from src.domains.runtime.agents.materializer.skill_dir_guard import resolve_skill_dir
    skill_dir = await asyncio.to_thread(
        resolve_skill_dir, skill_dir, repo_dir=cwd, log_tag="worker")
    prompt = (task.get("prompt") or "").replace("{{SKILL_DIR}}", skill_dir)
    from src.kernel.prompt_builder import is_task_business_base_degraded as _is_biz_degraded
    _prompt_biz_url = ("" if _is_biz_degraded(env)
                       else (env.get("GRAPE_SERVER_URL") or task.get("server_url") or ""))
    _prompt_runtime_url = env.get("RUNTIME_SERVER_URL") or task.get("server_url") or ""
    prompt = (prompt.replace("{{RUNTIME_SERVER_URL}}", _prompt_runtime_url)
                    .replace("{{SERVER_URL}}", _prompt_biz_url))
    try:
        from src.domains.runtime.engine.prerender_skip import apply_skip_prerender_logged
        prompt = apply_skip_prerender_logged(task, env, prompt, log, f"task {tid}")
    except Exception as _pre_e:
        log.warning(f"task {tid}: prerender degrade marker skipped: {_pre_e}")
    if _is_local_worker and _old_server_url and _local_base and _old_server_url != _local_base:
        prompt = prompt.replace(_old_server_url, _local_base)
        log.info(f"local worker: rewrote prompt server_url {_old_server_url} -> {_local_base}")
    from src.domains.runtime.engine.checkpoint import inject_resume
    prompt, _resumed = inject_resume(task, env, prompt, _ckpt)
    if _resumed:
        log.info(f"task {tid}: retry resumed from checkpoint {os.path.basename(_ckpt.path)}")
    elif int(task.get("_grape_resume_attempt") or 0) >= 2:
        log.info(f"task {tid}: retry without usable checkpoint, running from scratch")
    try:
        from src.domains.runtime.engine.worktree_guard import inject_reset_context
        prompt, _reset_notified = inject_reset_context(task, env, prompt)
        if _reset_notified:
            log.warning(f"task {tid}: worktree was reset before this run, "
                        f"reset context injected into env/prompt")
    except Exception as _rge:
        log.warning(f"task {tid}: worktree reset context inject failed: {_rge}")
    from src.domains.runtime.engine.worktree_guard import inject_wip_context
    prompt, _wip_notified = inject_wip_context(task, env, prompt, wt_dir=cwd)
    if _wip_notified:
        log.warning(f"task {tid}: WIP snapshot restore context injected into "
                    f"env/prompt")
    try:
        from src.domains.runtime.engine.repogit import (
            describe_git_write_mode, inject_git_write_context,
        )
        _wt_view = dict(task or {})
        _wt_view["worktree_dir"] = _wt_view.get("worktree_dir") or _wt
        _wt_view["task_id"] = _wt_view.get("task_id") or tid
        _wt_view["pr_number"] = (_wt_view.get("pr_number")
                                 or env.get("PR_NUMBER", "") or "")
        prompt, _git_write = inject_git_write_context(
            _wt_view, env, prompt, token=_get_task_token(task))
        if _git_write and not _git_write.get("writable"):
            _gw_level, _gw_msg = describe_git_write_mode(_git_write)
            if _gw_level == "error":
                log.error(f"task {tid}: {_gw_msg}")
            else:
                log.warning(f"task {tid}: {_gw_msg}")
    except Exception as _gwe:
        log.warning(f"task {tid}: git write context inject failed: {_gwe}")
    if _wt:
        try:
            _lease_ok = repogit.begin_workspace_lease(
                _wt, task_id=tid, owner=_wt_agent, session_id=_engine_session_id)
            if not _lease_ok:
                _lease_msg = (f"[workspace_lease_busy] task {tid} 工作区租约被其它会话持有，"
                              f"拒绝共用 {_wt}")
                log.error(_lease_msg)
                _res.dispose()
                return {"_error": _lease_msg, "_error_code": "WORKSPACE_LEASE_BUSY",
                        "_started": False}
            if tid and _engine_session_id:
                workspace.release = functools.partial(
                    repogit.release_workspace_lease, _wt, task_id=tid, session_id=_engine_session_id)
        except Exception as _lease_e:
            log.warning(f"task {tid}: workspace lease write failed {_wt}: {_lease_e}")
    try:
        from src.domains.runtime.engine.workspace_cache_env import maybe_inject_maven_env
        _mvn = maybe_inject_maven_env(env, cwd)
        if _mvn.get("applicable"):
            log.info(f"task {tid}: maven workspace cache wired "
                     f"repo={_mvn.get('repo_local') or '-'} "
                     f"seeded={(_mvn.get('preseed') or {}).get('copied') or []}")
            if _mvn.get("jdk17_home"):
                log.info(f"task {tid}: jdk17 available: "
                         f"JAVA_HOME={_mvn.get('jdk17_home')} "
                         f"candidates={_mvn.get('jdk_candidates')}")
            elif _mvn.get("jdk_candidates") is not None and not _mvn.get("jdk_java_home_respected"):
                log.warning(f"task {tid}: no JDK>=17 candidate found on this host "
                            f"(jvm root scan empty); target>=17 mvn builds will fail "
                            f"with 'invalid target release' (Issue #6568)")
    except Exception as _mv_e:
        log.warning(f"task {tid}: maven workspace env inject failed: {_mv_e}")
    # Issue #7735：npm/pnpm/yarn 依赖源覆盖 + 可写缓存 + 按锁文件 seed；不可达时预检告警。
    try:
        from src.domains.runtime.engine.workspace_cache_env import maybe_inject_npm_env
        _npm = maybe_inject_npm_env(env, cwd)
        if _npm.get("applicable"):
            log.info(f"task {tid}: npm workspace cache wired "
                     f"cache={_npm.get('cache_dir') or '-'} "
                     f"registry={_npm.get('effective_registry') or '-'} "
                     f"source={_npm.get('registry_source') or '-'}")
            from src.domains.runtime.engine.dependency_check import preflight_npm_registry
            preflight_npm_registry(task, env, workdir=cwd)
    except Exception as _npm_e:
        log.warning(f"task {tid}: npm workspace env inject failed: {_npm_e}")
    # Issue #7358：原生二进制缓存按架构分目录，并清理与主机架构不符的存量分发副本。
    try:
        from src.domains.runtime.engine.workspace_cache_env import (
            maybe_inject_native_cache_env_logged,
        )
        maybe_inject_native_cache_env_logged(env, cwd, log, f"task {tid}")
    except Exception as _nc_e:
        log.warning(f"task {tid}: native cache env inject failed: {_nc_e}")
    try:
        from src.domains.runtime.engine.dependency_check import (
            validate_workspace_execution_env,
        )
        validate_workspace_execution_env(task, env)
    except DependencyError as _wsde:
        log.error(f"task {tid}: workspace preflight failed: {_wsde}")
        _res.dispose()
        return {"_error": str(_wsde), "_started": False}
    except Exception as _wsde_e:
        log.warning(f"task {tid}: workspace preflight check skipped: {_wsde_e}")
    try:
        from src.kernel.prompt_builder import (
            ensure_task_business_base_env as _ensure_biz_env,
            is_task_business_base_degraded as _is_biz_degraded,
            SERVER_URL_MISSING_CODE as _SRV_MISSING,
            SERVER_URL_DEGRADED_CODE as _SRV_DEGRADED,
        )
        _svc_ok, _svc_msg = _ensure_biz_env(env, where="worker")
        if not _svc_ok:
            log.error(f"task {tid} {_svc_msg}")
            _res.dispose()
            return {"_error": _svc_msg, "_started": False,
                    "_error_code": (_SRV_DEGRADED if _is_biz_degraded(env)
                                    else _SRV_MISSING)}
    except Exception as _sbe:
        log.warning(f"task {tid}: server base env guard skipped: {_sbe}")
    prompt = _materialize_worker_skill(task, env, prompt, skill_dir)
    prompt = _normalize_prompt_skill_path(task, env, prompt, skill_dir)
    _sv_err = await _skill_consistency_gate(client, tid, task, skill_dir, _res,
                                            env=env, engine_name=engine_name)
    if _sv_err:
        return _sv_err
    proj_dir = _os.path.join(cwd, ".project-info")
    try:
        proj_files = json.loads(task.get("project_info_files") or "{}")
        proj_file_urls = json.loads(task.get("project_info_file_urls") or "{}")
        await _materialize_files(client, tid, proj_files, proj_file_urls, proj_dir,
                                 tag="project-info")
        prompt = prompt.replace("{{PROJECT_INFO_DIR}}", proj_dir)
    except Exception as e:
        log.warning(f"project-info materialize failed: {e}")
    know_dir = _os.path.join(cwd, ".knowledge")
    try:
        know_files = json.loads(task.get("knowledge_files") or "{}")
        know_file_urls = json.loads(task.get("knowledge_file_urls") or "{}")
        org_prefix = "org-context/"
        org_files = {k[len(org_prefix):]: v for k, v in know_files.items()
                     if str(k).startswith(org_prefix)}
        org_urls = {k[len(org_prefix):]: v for k, v in know_file_urls.items()
                    if str(k).startswith(org_prefix)}
        regular_files = {k: v for k, v in know_files.items()
                         if not str(k).startswith(org_prefix)}
        regular_urls = {k: v for k, v in know_file_urls.items()
                        if not str(k).startswith(org_prefix)}
        if regular_files or regular_urls:
            await _materialize_files(client, tid, regular_files, regular_urls,
                                     know_dir, tag="knowledge")
        prompt = prompt.replace("{{KNOWLEDGE_DIR}}", know_dir)
        if org_files or org_urls:
            org_dir = _os.path.join(cwd, ".org-context")
            await _materialize_files(client, tid, org_files, org_urls,
                                     org_dir, tag="org-context")
            prompt = prompt.replace("{{ORG_CONTEXT_DIR}}", org_dir)
    except Exception as e:
        log.warning(f"knowledge materialize failed: {e}")

    att_dir = _os.path.join(cwd, "attachments")
    try:
        from src.domains.runtime.engine.attachment_materialize import (
            apply_attachment_prompt, materialize_attachments, parse_attachments,
        )
        _atts = parse_attachments(task.get("attachments"))
        if not _atts:
            from src.domains.runtime.issues_center import collect_task_attachments
            _atts = collect_task_attachments(
                task.get("repo_key"), task.get("issue_id"), task.get("agent_type"))
        if _atts:
            _att_res = await asyncio.to_thread(workspace.wrap(materialize_attachments), _atts, att_dir)
            if _att_res.get("degraded"):
                log.warning(f"task {tid}: attachments degraded "
                            f"{[d.get('filename') for d in _att_res['degraded']]}")
        prompt, _att_missing = apply_attachment_prompt(
            prompt, att_dir, _atts,
            log_prefix=f"task {tid}: attachment prompt self-check")
        if _att_missing:
            log.warning(f"task {tid}: attachment path self-check missing: {_att_missing}")
    except Exception as e:
        log.warning(f"attachment materialize failed for task {tid}: {e}")

    _engine = engine_name or ""
    if "codearts" in _engine.lower():
        from src.domains.runtime.engine.codearts import (
            CODEARTS_PER_TASK_DATA_ENV, WRAPPER_STATE_OVERRIDDEN,
            codearts_per_task_data_enabled, note_wrapper_overridden,
            probe_wrapper_kernel_data_dir)
        if not codearts_per_task_data_enabled():
            log.info(f"[Agent:{task.get('agent_type') or ''}] codearts per-task data dir "
                     f"disabled ({CODEARTS_PER_TASK_DATA_ENV}=0), host cli-data in use")
        else:
            try:
                env["KERNEL_DATA_DIR"] = _prepare_codearts_data_dir(tid, cwd)
                _tasks_base = _os.environ.get("CODEARTS_TASKS_DIR", "/var/cache/codearts-tasks")
                _res.track_tmp_pattern(f"{_tasks_base}/{tid}")
                log.info(f"[Agent:{task.get('agent_type') or ''}] codearts data dir: {env['KERNEL_DATA_DIR']}")
                _wd_probe = probe_wrapper_kernel_data_dir()
                if _wd_probe.get("status") == WRAPPER_STATE_OVERRIDDEN:
                    _overridden_reason = note_wrapper_overridden(_wd_probe)
                    if _overridden_reason:
                        try:
                            from src.domains.runtime.engine.transient_retry import (
                                _append_task_error)
                            from src.domains.runtime.engine.codearts import (
                                codearts_data_dir_overridden_error_entry)
                            _append_task_error(
                                tid, codearts_data_dir_overridden_error_entry(
                                    _wd_probe, _overridden_reason))
                        except Exception as _oae:
                            log.warning(f"codearts data-dir-overridden error record failed: {_oae}")
            except Exception as e:
                log.warning(f"codearts data dir setup failed: {e}")

    try:
        if _repogit_cwd.is_git_agent(task.get("agent_type") or ""):
            from src.domains.runtime.engine.cli_env_guard import check_git_identity as _check_git_identity
            _gi = _check_git_identity(env=env, log=log.warning)
            if _gi.get("status") == "blocked":
                _gi_msg = f"git_identity_missing: {_gi.get('detail')}"
                log.warning(f"task {tid}: startup git identity self-check blocked: {_gi.get('detail')}")
                return {"_error": _gi_msg, "_started": False}
    except Exception as _gi_e:
        log.warning(f"task {tid}: git identity self-check skipped: {_gi_e}")

    done = None
    batch = []
    started = False
    _identity_sent = False

    async def _deliver_workspace_identity() -> None:
        nonlocal _identity_sent
        if not _ws_identity or _identity_sent:
            return
        try:
            _result = await client.task_start(tid, _ws_identity)
        except Exception as _wi_send_e:
            log.warning(f"task {tid}: workspace identity delivery failed: {_wi_send_e}")
            return
        if _result is None:
            log.warning(f"task {tid}: workspace identity delivery returned no response")
            return
        _identity_sent = True

    _last_flush = time.monotonic()
    _progress_probe = None
    try:
        from src.domains.runtime.engine.executor import stream_runtime
        _agent_label = f"[Agent:{task.get('agent_type') or ''}|repo:{task.get('repo_key') or ''}{_engine_tag}]"
        _esq_parts = [f"seq={task.get('event_seq') or '?'}"]
        _issue_num = (task.get("issue_id") or "").strip().lstrip("#")
        if _issue_num and _issue_num != "0":
            _esq_parts.append(f"issue:#{_issue_num}")
        _agent_type = task.get("agent_type") or ""
        if _agent_type:
            _esq_parts.append(f"agent:{_agent_type}")
        _repo_key = task.get("repo_key") or ""
        if _repo_key:
            _esq_parts.append(f"repo:{_repo_key}")
        if engine_name:
            _esq_parts.append(f"engine:{engine_name}")
        _esq = "|".join(_esq_parts)
        try:
            from src.domains.runtime.engine.liveness import ProgressProbe as _ProgressProbe
            _progress_probe = _ProgressProbe(label=f"[{_esq}]")
        except Exception:
            _progress_probe = None
        user_token = ""
        if (task.get("agent_type") or "") == "chat" or (task.get("event_type") or "") == "chat":
            _task_user_id = task.get("user_id") or 0
            if has_user_id(_task_user_id):
                try:
                    from src.api.deps import get_user_token_with_refresh
                    from src.domains.mgmt.public import get_grape_account_by_id
                    _acc = get_grape_account_by_id(_task_user_id)
                    if _acc:
                        user_token = get_user_token_with_refresh(_acc["username"], user_id=_task_user_id) or ""
                except Exception as e:
                    log.warning(f"chat user token resolve failed: {e}")
        try:
            from src.domains.runtime.engine.task_env_declaration import apply_declared_env
            apply_declared_env(env, cwd, label=f"task {tid}: ")
        except Exception as _decl_env_err:
            log.warning(f"task {tid}: repo declared env skipped: {_decl_env_err}")
        async for evt_type, data in _stream_runtime_async(
            prompt, cwd, _workspace=workspace, session_id=task.get("runtime_session_id") or "",
            event_type=task.get("event_type") or "",
            backend_name=_backend_for_engine(engine_name),
            account=task.get("account") or "", user_id=task.get("user_id") or 0,
            env_extra=env, bot_token=_get_task_token(task),
            user_token=user_token,
            agent_label=_agent_label,
            repo_key=task.get("repo_key") or "",
            event_seq=task.get("event_seq") or 0,
        ):
            if evt_type == "done":
                done = data
                try:
                    if isinstance(data, dict):
                        _ckpt.record_snapshot(data.get("progress_snapshot"))
                    _ckpt.flush()
                except Exception:
                    pass
                continue
            _usage_col.feed(evt_type, data)
            await _deliver_workspace_identity()
            if not started and evt_type in ("step_start", "text", "tool_use"):
                started = True
            if evt_type == "step_start":
                log.info(f"  [{_esq}] ▶ {data}")
            elif evt_type == "text":
                log.info(f"  [{_esq}] 💬 {str(data)[:120]}")
            elif evt_type == "reasoning":
                log.info(f"  [{_esq}] 🤔 {str(data)[:120]}")
            elif evt_type == "tool_use":
                log.info(f"  [{_esq}] 🔧 {str(data)[:150]}")
            elif evt_type == "step_finish":
                log.info(f"  [{_esq}] ✅ {data}")
            elif evt_type == "task:retry":
                log.warning(f"  [{_esq}] ↻ auto-retry: {data}")
            if _progress_probe is not None:
                _progress_probe.feed(evt_type)
                _progress_probe.check()
            batch.append({"type": evt_type, "data": data if not isinstance(data, str) else data})
            try:
                if evt_type == "step_start":
                    _progress_counts["step"] += 1
                elif evt_type == "tool_use":
                    _progress_counts["tool"] += 1
                _ckpt.feed(evt_type, data)
            except Exception:
                pass
            if should_compact(batch):
                batch = compact_messages(batch)
            _now = time.monotonic()
            if len(batch) >= 50 or (_last_flush and _now - _last_flush >= 0.5):
                _outcome = await _flush_report_batch(client, tid, batch)
                if _outcome == "terminal":
                    return _abort_task_terminal(task, engine_name, env, _res, started,
                                                "during execution")
                if _outcome == "ok":
                    batch = []
                _last_flush = _now
        await _deliver_workspace_identity()
        if batch:
            _outcome = await _flush_report_batch(client, tid, batch)
            if _outcome == "terminal":
                return _abort_task_terminal(task, engine_name, env, _res, started,
                                            "at final flush")
        _success = (done is not None
                    and not (isinstance(done, dict) and done.get("_error")))
        if _success:
            try:
                await asyncio.to_thread(workspace.wrap(_submit_linked_repo_prs), task, env,
                                        task.get("repo_key") or "")
            except Exception as _e:
                log.warning(f"linked PR submission failed for task {tid}: {_e}")
        await _report_llm_usage(client, tid, _usage_col, done)
        _res.dispose()
        if _success:
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    clear_wip_snapshot_for_task,
                )
                if clear_wip_snapshot_for_task(
                        task, token=_get_task_token(task), remap=_remap_cwd):
                    log.info(f"task {tid}: WIP snapshot cleared after completion")
            except Exception as _wce:
                log.warning(f"task {tid}: WIP snapshot cleanup failed: {_wce}")
        _cleanup_task_workdir(task, env)
        return done
    except CredentialRevokedError:
        log.error(f"task {tid}: credential revoked during execution, killing engine and aborting")
        _kill_stale_engine(task, _backend_for_engine(engine_name))
        _usage_col.abort()
        _res.dispose()
        _cleanup_task_workdir(task, env)
        raise
    except Exception as e:
        log.warning(f"task {tid} stream failed: {e}")
        if _progress_probe is not None:
            try:
                _snap = _progress_probe.snapshot()
                log.warning(
                    f"[progress][{_esq}] stream failed snapshot: verdict={_snap.get('progress_verdict')} "
                    f"kind={_snap.get('stall_kind')} "
                    f"no_effective_progress={_snap.get('last_effective_progress_sec')}s "
                    f"last_tool_call={_snap.get('last_tool_call_sec')}s "
                    f"last_reasoning={_snap.get('last_reasoning_sec')}s "
                    f"tool_calls={_snap.get('tool_calls')} events={_snap.get('events')}")
            except Exception:
                pass
        try:
            await _report_llm_usage(client, tid, _usage_col, done)
        except Exception:
            pass
        _res.dispose()
        _cleanup_task_workdir(task, env)
        return {"_error": str(e), "_started": started}


def _usage_payload(u: dict, engine: str = "") -> dict:
    from src.domains.runtime.engine.usage_collect import model_unknown

    def _n(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    suffix = str(u.get("_source_suffix") or "").strip()
    eng = (engine or "").strip().lower()
    if eng and suffix:
        src = f"{eng}:{suffix}"
    else:
        src = eng
    return {
        "provider": str(u.get("provider") or ""),
        "model": str(u.get("model") or "") or model_unknown(),
        "input": _n(u.get("input")),
        "output": _n(u.get("output")),
        "cache_read": _n(u.get("cache_read")),
        "cache_write": _n(u.get("cache_write")),
        "reasoning": _n(u.get("reasoning")),
        "turn": _n(u.get("turn")),
        "cost_usd": u.get("cost_usd"),
        "cost_status": str(u.get("cost_status") or (f"tier:{u.get('_tier')}" if u.get("_tier") else "")),
        "source": src,
    }


async def _report_llm_usage(client, tid: str, collector, done) -> None:
    try:
        sid = done.get("oc_session_id") if isinstance(done, dict) else ""
        usages = collector.finish(session_id=sid or "")
        if not usages and _usage_retry_engine(collector.engine):
            await asyncio.sleep(1.5)
            usages = collector.finish(session_id=sid or "")
        if not usages:
            mode = _usage_mode_of(collector.engine)
            if done and mode and mode != "none":
                log.warning(f"llm usage empty while task ran task={tid} "
                            f"engine={collector.engine} mode={mode} — usage chain broken?")
            return
        sent = 0
        for u in usages:
            await client.report_usage(tid, _usage_payload(u, collector.engine))
            sent += 1
        log.info(f"llm usage collected task={tid} engine={collector.engine} "
                 f"records={len(usages)} sent={sent}")
    except Exception as e:
        log.warning(f"llm usage collect/report failed task={tid}: {e}")


def _register_failed(ids: list[int], installed: list[dict]) -> bool:
    return (not ids) and bool(installed)


async def _register_with_credential_retry(client, runtimes, *, device_name: str,
                                          cli_version: str = "",
                                          local_skills=None, sleep=None,
                                          reregister_interval: float | None = None) -> tuple:
    _sleep = asyncio.sleep if sleep is None else sleep
    _installed = any(r.get("installed") for r in (runtimes or []))
    _fallback = (float(reregister_interval)
                 if reregister_interval is not None else _credential_retry_delay(0))
    while True:
        try:
            ids, probe_url = await client.register(
                runtimes, device_name=device_name, cli_version=cli_version,
                local_skills=local_skills)
        except CredentialRevokedError:
            raise
        _status, _text = _register_http_status(client)
        _kind = _register_rejection_kind(_status, _text)
        if _kind == "credential_rejected":
            raise CredentialRevokedError(f"register rejected with HTTP {_status}")
        if _kind != "gateway_403":
            if ids or not _installed:
                _reset_gateway_403_retry(client)
            return ids, probe_url
        _attempts, _delay = _note_gateway_403(
            client, now=time.monotonic(),
            reregister_interval=_fallback, error_text=_text)
        if _attempts > _credential_retry_limit():
            return ids, probe_url
        await _sleep(_delay)


async def _reregister(client, prev_installed, device_name, cli_version: str = "") -> tuple[list[int], dict, list] | None:
    from src.domains.runtime.engine.client import CredentialRevokedError
    await client.reset_session()
    log.warning("re-registering with server to refresh runtime ids...")
    try:
        _discovered = None
        _cloud_prev = [r for r in (prev_installed or [])
                       if (r.get("runtime_type") or "") == "cloud"]
        _register_payload = None
        if _cloud_prev:
            installed = list(prev_installed)
            _register_payload = installed
        elif (os.environ.get("CLOUD_WORKER_PROVIDER", "") or "").strip():
            installed = list(prev_installed or [])
            _register_payload = installed
        else:
            _discovered = _discover_local_runtimes()
            installed = [r for r in _discovered if r.get("installed")]
            _register_payload = _discovered
        _installed_now = [r for r in (installed or []) if r.get("installed")]
        from src.domains.runtime.engine.engine_exclude import filter_excluded
        _prev_installed_count = sum(
            1 for r in filter_excluded(prev_installed, entry="reregister_snapshot")
            if r.get("installed"))
        if _discovered is not None and not _discovered and _prev_installed_count >= 1:
            log.warning("re-scan returned nothing while snapshot had "
                        f"{_prev_installed_count} installed engine(s); keeping snapshot "
                        "(transient scan?)")
            return None
        if not _installed_now and _prev_installed_count >= 2:
            log.warning("re-scan found no installed engines while snapshot had "
                        f"{_prev_installed_count}; keeping snapshot (transient scan?)")
            return None
        _ls = _scan_local_skills()
        _payload = installed if _register_payload is None else _register_payload
        ids, _probe = await client.register(_payload, device_name=device_name, cli_version=cli_version, local_skills=_ls)
        _status, _text = _register_http_status(client)
        _kind = _register_rejection_kind(_status, _text)
        if _kind == "credential_rejected":
            raise CredentialRevokedError(f"register rejected with HTTP {_status}")
        if _kind == "gateway_403":
            return None
        if ids:
            await _recover_orphans(client, ids, phase="reregister")
            engine_by_rid = _engine_by_rid_from_register(client, ids, installed, device_name)
            log.info(f"re-registered successfully, new runtime ids: {ids}")
            log.info("runtime_reregister_event: " + json.dumps({
                "event": "reregistered", "result": "ok",
                "runtime_ids": ids, "engines": len(installed or [])}))
            metrics_reregister("reregistered", result="ok")
            return ids, engine_by_rid, installed
        if not installed:
            log.info("re-registered with no installed engines (normal state); "
                     "stale/unavailable runtime rows were marked offline-capable")
            return [], {}, []
        log.warning("re-register returned empty ids despite installed engines")
    except CredentialRevokedError:
        raise
    except Exception as e:
        log.warning(f"re-register failed: {e}")
        log.warning("runtime_reregister_event: " + json.dumps({
            "event": "reregister_failed", "result": "failed",
            "error_type": type(e).__name__,
            "errno": getattr(e, "errno", None)}))
        metrics_reregister("reregister_failed", result="failed")
    return None


def _probe_runtimes_detail(client):
    return getattr(client, "last_register_detail", None)


def _engine_by_rid_from_register(client, ids, installed, device_name=""):
    from src.domains.runtime.engine.instances import instance_name
    _installed = installed or []
    _name_by_rid = {}
    for _rt in (_probe_runtimes_detail(client) or []):
        if isinstance(_rt, dict) and _rt.get("id") is not None:
            _name_by_rid[_rt["id"]] = str(_rt.get("name") or "").strip().lower()
    _local_by_name = {str(r.get("name") or "").strip().lower(): r for r in _installed}
    engine_by_rid = {}
    for _idx, rid in enumerate(ids):
        _nm = _name_by_rid.get(rid, "")
        _r = _local_by_name.get(_nm) if _nm else None
        if _r is None:
            _r = _installed[_idx] if _idx < len(_installed) else {}
        engine_by_rid[rid] = instance_name(_r.get("name", ""), device_name, 0)
    return engine_by_rid


_report_queue_obj = None


def _report_queue():
    global _report_queue_obj
    if _report_queue_obj is None:
        from src.domains.runtime.engine.worker_report_queue import WorkerReportQueue
        _report_queue_obj = WorkerReportQueue()
    return _report_queue_obj


async def _report_replay_loop(client):
    _interval = float(os.environ.get("GRAPE_WORKER_REPORT_REPLAY_INTERVAL", "10"))
    while True:
        try:
            from src.domains.runtime.engine.worker_report_queue import replay_pending_reports
            q = _report_queue()
            if q.size():
                await replay_pending_reports(client, q)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"worker_report_queue: replay loop error: {e}")
        await asyncio.sleep(_interval)


def _liveness_heartbeat_path() -> str:
    from src.kernel.config import LOG_DIR
    return os.path.join(LOG_DIR, "worker-heartbeat")


def _touch_liveness_heartbeat() -> None:
    try:
        _path = _liveness_heartbeat_path()
        _parent = os.path.dirname(_path)
        if _parent:
            os.makedirs(_parent, exist_ok=True)
        with open(_path, "a", encoding="utf-8"):
            pass
        os.utime(_path, None)
    except Exception as _e:
        log.debug(f"liveness heartbeat touch failed: {type(_e).__name__}: {_e}")


_STARTUP_HEARTBEAT_ENV = "RUNTIME_HEARTBEAT_INTERVAL"
_STARTUP_HEARTBEAT_FLOOR = 0.05
_STARTUP_HEARTBEAT_DEFAULT = 15.0


def _startup_heartbeat_interval(override: float | None = None) -> float:
    if override is not None:
        return max(float(override), _STARTUP_HEARTBEAT_FLOOR)
    return max(_env_float(_STARTUP_HEARTBEAT_ENV, _STARTUP_HEARTBEAT_DEFAULT),
               _STARTUP_HEARTBEAT_FLOOR)


async def _startup_heartbeat_ticker(interval: float | None = None) -> None:
    _iv = _startup_heartbeat_interval(interval)
    while True:
        _touch_liveness_heartbeat()
        await asyncio.sleep(_iv)


@contextlib.asynccontextmanager
async def _startup_liveness():
    _touch_liveness_heartbeat()
    _task = asyncio.create_task(_startup_heartbeat_ticker())
    try:
        yield
    finally:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        except Exception as _e:
            log.warning(f"startup heartbeat ticker exited with error: "
                        f"{type(_e).__name__}: {_e}")


async def _presence_heartbeat_loop(client, runtime_ids, interval: float,
                                   on_heartbeat=None, busy_slots_fn=None) -> None:
    while True:
        _touch_liveness_heartbeat()
        try:
            _metrics = None
            if busy_slots_fn is not None:
                _metrics = {"busy_slots": int(busy_slots_fn())}
            _resp = await client.heartbeat(runtime_ids, metrics=_metrics, upgrading=_worker_upgrading(),
                                         upgrade_status=_get_upgrade_status())
            if on_heartbeat is not None:
                on_heartbeat(_resp)
        except Exception as _e:
            log.debug(f"presence heartbeat failed (will retry): {_e}")
        await asyncio.sleep(interval)


def _worker_upgrading() -> bool:
    try:
        from src.domains.runtime.agents.termination_attribution import upgrade_window_active
        return bool(upgrade_window_active())
    except Exception as _e:
        log.debug(f"upgrade window state unavailable: {type(_e).__name__}: {_e}")
        return False


CLAIM_IDLE_BACKOFF_MAX_SECONDS = 30.0


def _claim_wait_seconds_env() -> float:
    try:
        return max(0.0, float(os.environ.get("RUNTIME_CLAIM_WAIT_SECONDS", "30")))
    except (TypeError, ValueError):
        return 30.0


def _claim_idle_interval(active: bool, poll_interval: float) -> float:
    floor = max(float(poll_interval or 0), 0.0)
    return floor if active else max(floor, CLAIM_IDLE_BACKOFF_MAX_SECONDS)


async def _claim_directed_task(client, rid, spec, *, supports_obs_url=False,
                               prefer_fallback=False):
    _tid = str((spec or {}).get("task_id") or "")
    _seq = int((spec or {}).get("event_seq") or 0)
    if not _tid or not _seq:
        return None
    _tag = str((spec or {}).get("tag") or "")
    if _tag:
        return await client.claim_by_tag_bound(
            rid, _tag, expected_task_id=_tid, expected_event_seq=_seq,
            supports_obs_url=supports_obs_url, prefer_fallback=prefer_fallback)
    return await client.claim_bound(
        rid, expected_task_id=_tid, expected_event_seq=_seq,
        supports_obs_url=supports_obs_url, prefer_fallback=prefer_fallback)


async def _run_loop(client, runtime_ids, poll_interval, heartbeat_interval, max_concurrent,
                    engine_by_rid: dict | None = None, installed=None, device_name="",
                    _test_execute=None, _test_active=None, _test_active_tasks=None,
                    _test_active_task_objs=None, _execute_fn=None,
                    _test_active_run_tokens=None, claim_wait_seconds: float | None = None):
    active_sessions = _test_active if _test_active is not None else set()
    active_tasks = _test_active_tasks if _test_active_tasks is not None else {}
    active_task_objs = _test_active_task_objs if _test_active_task_objs is not None else {}
    active_run_tokens = (_test_active_run_tokens if _test_active_run_tokens is not None else {})
    _wake_claims: dict[int, list[dict]] = {}
    _wake_event = asyncio.Event()

    def _absorb_wake_claims(resp) -> None:
        if not isinstance(resp, dict):
            return
        _items = resp.get("wake_claims")
        if not _items:
            return
        _added = False
        for _it in _items:
            if not isinstance(_it, dict):
                continue
            try:
                _wrid = int(_it.get("runtime_id") or 0)
            except (TypeError, ValueError):
                continue
            _wtid = str(_it.get("task_id") or "")
            try:
                _wseq = int(_it.get("event_seq") or 0)
            except (TypeError, ValueError):
                _wseq = 0
            if _wrid <= 0 or not _wtid or not _wseq:
                continue
            _lst = _wake_claims.setdefault(_wrid, [])
            if any(_x.get("task_id") == _wtid for _x in _lst):
                continue
            _lst.append({"task_id": _wtid, "event_seq": _wseq,
                         "tag": str(_it.get("tag") or "")})
            _added = True
        if _added:
            _wake_event.set()
    _restart_count = {}
    _stale_tokens: set = set()
    hermes_active_tids = set()
    _requeue_cooldown = {}
    _busy_log_at = -1.0e9
    _sid_watchdog_last = 0.0
    _workspace_patrol_last = asyncio.get_running_loop().time()
    last_heartbeat = 0.0
    _empty_ids_warn_at = 0.0
    _empty_ids_warn_interval_s = _empty_ids_warn_interval()
    _capacity_warn_at = -_empty_ids_warn_interval_s
    _server_engine_cap = 0
    if claim_wait_seconds is None:
        claim_wait_seconds = _claim_wait_seconds_env()
    claim_wait_seconds = max(0.0, float(claim_wait_seconds or 0))

    async def _purge_active_task(tid: str) -> None:
        _obj = active_task_objs.get(tid)
        _sid = active_tasks.get(tid, "")
        _old_tok = str(active_run_tokens.get(tid, "") or "")
        if _old_tok:
            _stale_tokens.add((tid, _old_tok))
        if _obj:
            _abort_usage_collector(_obj)
            try:
                _bk = _backend_for_engine(_obj.get("_engine_name") or "")
                await asyncio.get_running_loop().run_in_executor(
                    None, _kill_stale_engine, _obj, _bk)
            except Exception as _ke:
                log.warning(f"purge {tid}: kill stale engine failed: {_ke}")
        active_sessions.discard(_sid)
        active_tasks.pop(tid, None)
        active_task_objs.pop(tid, None)
        active_run_tokens.pop(tid, None)
        try:
            _report_queue().remove(tid)
        except Exception as _qe:
            log.debug(f"purge {tid}: drop pending reports skipped: {_qe}")

    def _effective_engine_cap() -> int:
        _count = max(1, len(runtime_ids or []))
        _cap = _shard_max_concurrent(int(max_concurrent), _count)
        if _server_engine_cap > 0:
            _cap = min(_cap, _server_engine_cap)
        return max(1, int(_cap))

    def _engine_active_count(rid) -> int:
        try:
            _rid = int(rid)
        except (TypeError, ValueError):
            return 0
        return sum(1 for _obj in active_task_objs.values()
                   if isinstance(_obj, dict)
                   and int(_obj.get("_runtime_id") or 0) == _rid)

    def _has_free_slot(engine_name: str = "", rid=None) -> bool:
        if len(active_sessions) >= max_concurrent:
            return False
        if rid is not None and _engine_active_count(rid) >= _effective_engine_cap():
            return False
        if engine_name == "hermes" and hermes_active_tids:
            return False
        return True

    def _a2a_wait_parent_hint() -> str:
        for _t in active_task_objs.values():
            if (str(_t.get("event_type") or "") == "chat"
                    or str(_t.get("agent_type") or "") == "chat"):
                return ("; a chat parent task is holding a slot and may be waiting on an "
                        "a2a child — the child cannot be scheduled until a slot frees")
        return ""

    async def _requeue_claimed(tid: str, sid: str, reason: str, *,
                              run_token: str = "") -> None:
        try:
            await client.requeue(tid, force=True, run_token=run_token,
                                 queue_wait=reason)
        except Exception as e:
            log.warning(f"requeue task {tid} on {reason} failed: {e}")
        if active_tasks.get(tid) == sid:
            active_sessions.discard(sid)
        active_tasks.pop(tid, None)
        active_task_objs.pop(tid, None)
        active_run_tokens.pop(tid, None)
        hermes_active_tids.discard(tid)

    _start_worker_probe()
    try:
        asyncio.create_task(_report_replay_loop(client), name="worker-report-replay")
    except Exception as e:
        log.warning(f"start report replay loop failed: {e}")
    asyncio.create_task(_presence_heartbeat_loop(
        client, runtime_ids, heartbeat_interval,
        on_heartbeat=_absorb_wake_claims,
        busy_slots_fn=lambda: min(len(active_sessions), int(max_concurrent))),
        name="worker-presence-heartbeat")
    heartbeat_fail_streak = 0
    HEARTBEAT_FAIL_THRESHOLD = 3
    RE_REGISTER_INTERVAL = _REREGISTER_INTERVAL
    last_reregister = asyncio.get_running_loop().time()
    last_fast_discover = last_reregister
    engine_by_rid = engine_by_rid or {}
    _tags_probe_scene = (os.environ.get("GRAPE_SCENE_ID") or "").strip()
    _tags_probe_reporters: dict = {}

    def _tags_probe_reporter(rid):
        return tags_probe_reporter_for(_tags_probe_reporters, rid, scene=_tags_probe_scene)

    pending_upgrade = False
    upgrade_target_version = ""
    upgrade_fail_count = 0
    last_upgrade_attempt = 0.0
    last_version_check = 0.0
    _local_ver_cached = ""
    _hb_session_just_reset = False
    UPGRADE_BACKOFF_BASE = float(os.environ.get("RUNTIME_UPGRADE_BACKOFF_BASE", "60"))
    UPGRADE_BACKOFF_MAX = float(os.environ.get("RUNTIME_UPGRADE_BACKOFF_MAX", "1800"))
    UPGRADE_MAX_RETRIES = int(os.environ.get("RUNTIME_UPGRADE_MAX_RETRIES", "5"))
    VERSION_CHECK_INTERVAL = float(os.environ.get("RUNTIME_VERSION_CHECK_INTERVAL", "3600"))

    while True:
        try:
            _reap_defunct_children()
        except Exception as _re:
            log.debug(f"defunct reap in poll loop failed: {_re}")
        now = asyncio.get_running_loop().time()
        if now - _workspace_patrol_last >= _workspace_patrol_interval():
            _workspace_patrol_last = now
            await _patrol_workspaces_active(active_task_objs)
        _rrc = await _reregister_cycle(
            client, installed, device_name, now=now,
            last_reregister=last_reregister, last_fast_scan=last_fast_discover,
            cli_version=_read_local_worker_version(),
            reregister_interval=RE_REGISTER_INTERVAL)
        last_reregister = _rrc["last_reregister"]
        last_fast_discover = _rrc["last_fast_scan"]
        if _rrc["did"] and _rrc["ok"]:
            _new_ids = _rrc["runtime_ids"]
            if _new_ids is not None:
                runtime_ids[:] = _new_ids
            if _rrc["engine_by_rid"]:
                engine_by_rid = _rrc["engine_by_rid"]
            installed = _rrc["installed"]
            heartbeat_fail_streak = 0
            prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)

        _shuffled_rids = list(runtime_ids)
        if not _shuffled_rids and _is_cloud_worker_mode() and (now - _empty_ids_warn_at) >= _empty_ids_warn_interval_s:
            _empty_ids_warn_at = now
            log.warning("cloud worker: runtime_ids is empty — no engine to claim; "
                        "waiting for template refresh to register cloud engines")
        random.shuffle(_shuffled_rids)
        _reregister_due = False
        _round_t0 = asyncio.get_running_loop().time()
        _claimed_any = False
        _capacity_skipped = False
        _busy_this_round = False
        _round_claim_wait = claim_wait_seconds if len(runtime_ids) <= 1 else 0.0
        for rid in _shuffled_rids:
            if _busy_this_round:
                break
            try:
                _claim_resp = None
                _db_tags = []
                _probe_reason = ""
                try:
                    _probe = getattr(client, "probe_tags", None)
                    if _probe is not None:
                        _db_tags, _probe_reason = await _probe(rid)
                    else:
                        _db_tags = await client.get_tags(rid)
                except Exception as _pe:
                    _db_tags, _probe_reason = [], "network"
                    log.warning(f"runtime tags probe rid={rid} error: {_pe}")
                if _handle_tags_probe_result(_tags_probe_reporter(rid), rid, _probe_reason,
                                             engine_by_rid.get(rid, "")):
                    _reregister_due = True
                if _probe_reason == "id_missing":
                    continue
                if not _has_free_slot(engine_by_rid.get(rid, ""), rid):
                    _capacity_skipped = True
                    if len(active_sessions) >= max_concurrent:
                        _busy_this_round = True
                    if now - _capacity_warn_at >= _empty_ids_warn_interval_s:
                        _capacity_warn_at = now
                        log.info(
                            f"worker at capacity (sessions {len(active_sessions)}/{max_concurrent}, "
                            f"hermes_active={len(hermes_active_tids)}), skip claim this round"
                            + _a2a_wait_parent_hint())
                    continue
                for _spec in _wake_claims.pop(rid, []):
                    try:
                        _wresp = await _claim_directed_task(
                            client, rid, _spec,
                            supports_obs_url=_OBS_SUPPORT, prefer_fallback=_OBS_FALLBACK)
                    except Exception as _we:
                        log.warning(f"directed bound claim rid={rid} "
                                    f"task={_spec.get('task_id')} failed: {_we}")
                        _wresp = None
                    if _wresp and _wresp.get("task"):
                        _claim_resp = _wresp
                        log.info(f"task {(_wresp.get('task') or {}).get('id')} claimed via "
                                 f"directed bound claim (rid={rid}, Issue #7400)")
                        break
                if _db_tags and not (_claim_resp and _claim_resp.get("task")):
                    for _tag in _db_tags:
                        _resp = await client.claim_by_tag(rid, _tag,
                                                          supports_obs_url=_OBS_SUPPORT,
                                                          prefer_fallback=_OBS_FALLBACK,
                                                          wait_seconds=0.0)
                        if _resp and _resp.get("task"):
                            _claim_resp = _resp
                            break
                        if _resp and _resp.get("scan_request") and not _claim_resp:
                            _claim_resp = _resp
                if not _claim_resp or not _claim_resp.get("task"):
                    _legacy_wait = (_round_claim_wait
                                    if not (_claim_resp and _claim_resp.get("scan_request"))
                                    else 0.0)
                    _legacy_resp = await client.claim(rid, supports_obs_url=_OBS_SUPPORT,
                                              prefer_fallback=_OBS_FALLBACK,
                                              wait_seconds=_legacy_wait)
                    if _legacy_resp and _legacy_resp.get("task"):
                        _claim_resp = _legacy_resp
                    elif _legacy_resp and _legacy_resp.get("scan_request") and not _claim_resp:
                        _claim_resp = _legacy_resp
            except CredentialRevokedError:
                _note_credential_invalid(client, device_name, installed,
                                        reason="401 on claim")
                _credential_revoked.set()
                break
            except Exception as e:
                if isinstance(e, RuntimeIdMissingError):
                    _handle_tags_probe_result(_tags_probe_reporter(rid), rid, "id_missing",
                                              engine_by_rid.get(rid, ""))
                    _reregister_due = True
                    continue
                log.warning(f"claim rid={rid} failed: {e}")
                heartbeat_fail_streak += 1
                continue
            if _claim_resp and _claim_resp.get("scan_request"):
                try:
                    _engine_name = engine_by_rid.get(rid, "")
                    _engine_type = _backend_for_engine(_engine_name)
                    _skill_details = _scan_local_skills_with_detail(_engine_type)
                    await client.report_skills(rid, _skill_details)
                    log.info(f"skill scan completed for rid={rid}, reported {len(_skill_details)} skills")
                except Exception as _se:
                    log.warning(f"skill scan failed for rid={rid}: {_se}")
            task = (_claim_resp or {}).get("task") if _claim_resp else None
            if not task:
                continue
            _claimed_any = True
            tid = task.get("id", "")
            e = engine_by_rid.get(rid, "")
            if tid in active_tasks:
                _rt_new = str((task or {}).get("started_at") or "")
                _rt_old = str(active_run_tokens.get(tid, "") or "")
                if _rt_new and _rt_old and _rt_new != _rt_old:
                    if _restart_count.get(tid, 0) >= 2:
                        log.warning(f"task {tid} re-dispatched again (run_token {_rt_old} -> "
                                    f"{_rt_new}), restart cap reached, skip")
                        continue
                    _restart_count[tid] = _restart_count.get(tid, 0) + 1
                    log.warning(f"task {tid} re-dispatched (run_token {_rt_old} -> {_rt_new}), "
                                f"purge stale engine and restart (restart #{_restart_count[tid]})")
                    await _purge_active_task(tid)
                else:
                    log.debug(f"task {tid} already active, skip")
                    continue
            sid = task.get("issue_session_id") or task.get("agent_session_id") or ""
            _run_token = str(task.get("started_at") or "")
            log.info(f"task {tid} claimed: rid={rid} engine={e or '-'} sid={sid or '-'}")
            if sid in active_sessions:
                _now = asyncio.get_running_loop().time()
                _last = _requeue_cooldown.get(sid, 0)
                if _now - _last < 60:
                    await _requeue_claimed(tid, sid, _SESSION_BUSY_QUEUE_REASON,
                                           run_token=_run_token)
                    continue
                _requeue_cooldown[sid] = _now
                log.warning(f"claim conflict: session {sid} busy, requeue task {tid}")
                await _requeue_claimed(tid, sid, _SESSION_BUSY_QUEUE_REASON,
                                       run_token=_run_token)
                continue
            _block_reason = ""
            if (len(active_sessions) >= max_concurrent
                    or _engine_active_count(rid) >= _effective_engine_cap()):
                _block_reason = "worker_capacity"
            elif e == "hermes" and hermes_active_tids:
                _block_reason = "hermes_serial"
            if _block_reason:
                _pc_hint = ""
                if str(task.get("event_type") or "") == "a2a_event":
                    _pc_hint = ("; if a parent task on this worker is synchronously waiting "
                                "for this a2a child, it cannot be scheduled until a slot frees")
                log.warning(
                    f"claimed task {tid} cannot execute ({_block_reason}: sessions "
                    f"{len(active_sessions)}/{max_concurrent}), requeue{_pc_hint}")
                if _block_reason == "worker_capacity":
                    _busy_this_round = True
                    _busy_now = asyncio.get_running_loop().time()
                    if _busy_now - _busy_log_at >= 60.0:
                        _busy_log_at = _busy_now
                        log.info(
                            f"worker busy: slots {len(active_sessions)}/{max_concurrent}, "
                            f"requeue {tid}")
                await _requeue_claimed(tid, sid, _WORKER_CAPACITY_QUEUE_REASON,
                                       run_token=_run_token)
                continue
            active_sessions.add(sid)
            active_tasks[tid] = sid
            task["_engine_name"] = e
            task["_runtime_id"] = rid
            task["_claim_time"] = asyncio.get_running_loop().time()
            active_task_objs[tid] = task
            active_run_tokens[tid] = str((task or {}).get("started_at") or "")
            if e == "hermes":
                hermes_active_tids.add(tid)

            async def _wrap_inner(t=task, _tid=tid, s=sid, e=engine_by_rid.get(rid, "")):
                from src.domains.runtime.engine.task_timeout import (timeout_retry_count,
                                                      retry_backoff_sec)
                from src.domains.runtime.engine.timeout_policy import resolve_policy as _resolve_policy
                _to_policy = _resolve_policy(task=t)
                task_timeout = float(_to_policy["task_timeout"])
                _timeout_src = str(_to_policy.get("task_timeout_source") or "")
                _retry_max = timeout_retry_count(t)
                _retry_backoff = retry_backoff_sec()
                _start_ok = False
                for _start_attempt in range(3):
                    try:
                        _start_result = await client.task_start(_tid)
                        if _start_result is not None:
                            _start_ok = True
                            break
                    except Exception as _se:
                        log.warning(f"task_start attempt {_start_attempt+1}/3 for {_tid} failed: {_se}")
                    if _start_attempt < 2:
                        await asyncio.sleep(1)
                if not _start_ok:
                    log.warning(f"task_start 3 attempts all failed for {_tid}, failing task to avoid dispatched stall")
                    try:
                        await client.fail(_tid, "task_start failed after 3 retries (network error)")
                    except Exception:
                        pass
                    return
                log.info(f"task {_tid} executing: engine={e or '-'} sid={s or '-'}")
                _TIMED_OUT = object()
                _result = _TIMED_OUT
                _timeout_attempts = 0
                _timeout_reason = ""
                _timeout_snapshot = {}
                try:
                    if _test_execute is not None:
                        await _test_execute(client, t, e)
                    elif _execute_fn is not None:
                        _cloud_budget = _to_policy.get("total_budget")
                        _cloud_policy = dict(_to_policy)
                        _cloud_policy["total_budget"] = (
                            float(task_timeout) if _cloud_budget is None
                            else float(_cloud_budget))
                        try:
                            _result = await _await_exec_with_progress(
                                _execute_fn(client, t, e),
                                task_id=_tid,
                                task_timeout=task_timeout,
                                policy=_cloud_policy)
                        except asyncio.TimeoutError as _te:
                            _timeout_attempts = 1
                            _timeout_reason = str(_te.args[0]) if _te.args else ""
                            _timeout_snapshot = dict(
                                getattr(_te, "timeout_snapshot", None) or {})
                            log.warning(
                                f"cloud task {_tid} timed out after {task_timeout}s "
                                f"(source={_timeout_src}, "
                                f"reason={_timeout_reason or 'timeout'}), "
                                f"killing sandbox and failing")
                            _kill_stale_engine(t, _backend_for_engine(e))
                            _abort_usage_collector(t)
                            record_task_term_cause(
                                _tid, "task_timeout",
                                f"cloud watchdog kill after {task_timeout}s")
                            _result = _TIMED_OUT
                    else:
                        _loop_time = asyncio.get_running_loop().time
                        _raw_total = _to_policy.get("total_budget")
                        if _raw_total is None:
                            _raw_total = task_timeout
                        try:
                            _total_budget = float(_raw_total)
                        except (TypeError, ValueError):
                            _total_budget = float(task_timeout)
                        _budget_deadline = _loop_time() + _total_budget
                        for _attempt in range(1, _retry_max + 2):
                            if _attempt > 1:
                                _remaining = _budget_deadline - _loop_time()
                                if _remaining <= 0 or _remaining <= _retry_backoff:
                                    log.warning(
                                        f"task {_tid} skip timeout auto-retry "
                                        f"{_attempt - 1}/{_retry_max}: remaining "
                                        f"budget {_remaining:.3f}s <= backoff "
                                        f"{_retry_backoff}s (exhausted/crossing deadline)")
                                    break
                                log.info(f"task {_tid} timeout auto-retry {_attempt - 1}/{_retry_max}"
                                         f" (backoff {_retry_backoff}s, remaining "
                                         f"{_remaining:.1f}s, resume from checkpoint)")
                                await asyncio.sleep(_retry_backoff)
                                t["_grape_resume_attempt"] = _attempt
                            try:
                                _attempt_policy = dict(_to_policy)
                                _attempt_policy["total_budget"] = max(
                                    0.0, _budget_deadline - _loop_time())
                                _result = await _await_exec_with_progress(
                                    _execute_task(client, t, e),
                                    task_id=_tid,
                                    task_timeout=task_timeout,
                                    policy=_attempt_policy)
                                break
                            except asyncio.TimeoutError as _te:
                                _timeout_attempts = _attempt
                                _timeout_reason = str(_te.args[0]) if _te.args else ""
                                _timeout_snapshot = dict(
                                    getattr(_te, "timeout_snapshot", None) or {})
                                _remaining = _budget_deadline - _loop_time()
                                _will_retry = (_attempt <= _retry_max
                                               and _remaining > 0
                                               and _remaining > _retry_backoff)
                                log.warning(
                                    f"task {_tid} timed out after {task_timeout}s (attempt "
                                    f"{_attempt}/{_retry_max + 1}, source={_timeout_src}, "
                                    f"reason={_timeout_reason or 'timeout'}), killing "
                                    f"child processes and failing" +
                                    (", will retry" if _will_retry else ""))
                                _kill_stale_engine(t, _backend_for_engine(e))
                                _abort_usage_collector(t)
                                if _will_retry:
                                    from src.domains.runtime.engine.worktree_guard import (
                                        wip_snapshot_for_task,
                                    )
                                    wip_snapshot_for_task(
                                        t, token=_get_task_token(t),
                                        remap=_remap_cwd)
                                record_task_term_cause(
                                    _tid, "task_timeout",
                                    f"watchdog kill after {task_timeout}s (attempt {_attempt})")
                                _result = _TIMED_OUT
                            finally:
                                _es = t.pop("__exec_span__", None)
                                if _es is not None:
                                    try:
                                        _es.set_attribute("task.attempt", _attempt)
                                        _es.end()
                                    except Exception:
                                        pass
                except CredentialRevokedError:
                    log.error(f"task {_tid}: credential revoked, signaling main loop to exit")
                    _credential_revoked.set()
                    return
                except Exception as _exec_err:
                    log.error(f"task {_tid}: execution crashed: {type(_exec_err).__name__}: {_exec_err}")
                    try:
                        await client.fail(_tid, f"execution crashed: {type(_exec_err).__name__}: {_exec_err}")
                    except Exception as _fe:
                        log.warning(f"task {_tid}: fail report after crash failed: {_fe}")
                    return
                _run_token = (t or {}).get("started_at") or ""
                _task_engine_uid = str((t or {}).get("engine_uid") or "").strip().lower()

                async def _do_report(kind: str, text: str, exit_code: int, **kw):
                    try:
                        from src.domains.runtime.engine.prerender_skip import (
                            annotate_task_result_text,
                        )
                        text = annotate_task_result_text(t, text)
                        from src.domains.runtime.engine.dependency_check import (
                            annotate_npm_degrade_text,
                        )
                        text = annotate_npm_degrade_text(t, text)
                    except Exception as _ann_e:
                        log.warning(f"task {_tid}: prerender degrade annotation failed: {_ann_e}")
                    _cur_tok = str(active_run_tokens.get(_tid, "") or "")
                    if (_tid, _run_token) in _stale_tokens or (_run_token and _cur_tok and _cur_tok != _run_token):
                        log.info(f"task {_tid}: drop stale report {kind} "
                                 f"(run_token {_run_token} != current {_cur_tok})")
                        return
                    q = _report_queue()
                    q.add({"task_id": _tid, "status": kind, "result_text": text,
                           "exit_code": exit_code, "run_token": _run_token,
                           "session_id": kw.get("session_id", ""),
                           "work_dir": kw.get("work_dir", ""),
                           "engine": kw.get("engine", e),
                           "task_errors": kw.get("task_errors") or [],
                           "error_code": str(kw.get("error_code") or ""),
                           "write_denied": bool(kw.get("write_denied")),
                           "engine_uid": _task_engine_uid})
                    q.mark_inflight(_tid)
                    try:
                        if kind == "failed":
                            resp = await client.fail(_tid, text, exit_code=exit_code, run_token=_run_token,
                                                     engine_uid=_task_engine_uid,
                                                     error_code=str(kw.get("error_code") or ""),
                                                     task_errors=kw.get("task_errors") or [])
                        else:
                            resp = await client.complete(_tid, text, exit_code, run_token=_run_token,
                                                         engine_uid=_task_engine_uid, **kw)
                    except Exception:
                        return
                    finally:
                        q.clear_inflight(_tid)
                    if resp is not None:
                        q.remove(_tid)

                if _test_execute is None:
                    try:
                        if _result_is_error(_result):
                            take_task_term_cause(_tid)
                            if _result.get("_skip_terminal"):
                                _skip_terminal = True
                            else:
                                _skip_terminal = (bool(_result.get("_requeued"))
                                                  and bool(_result.get("_infra")))
                            if _skip_terminal:
                                log.info(f"task {_tid}: skip terminal report, task requeued "
                                         f"(reason={_result.get('_error', '')[:120]})")
                            else:
                                _err_msg = _result_failure_reason(_result)
                                _stderr_hint = _failure_stderr_hint(_result)
                                if _stderr_hint and _stderr_hint not in _err_msg:
                                    _err_msg = f"{_err_msg} | stderr: {_stderr_hint}"
                                await _do_report("failed", _err_msg, -1,
                                                 error_code=(_result.get("_error_code")
                                                              or _result.get("error_code")),
                                                 task_errors=_report_error_evidence(_result))
                        elif _result is _TIMED_OUT:
                            _ps_txt = ""
                            _exec_phase = "execution"
                            try:
                                from src.domains.runtime.engine.checkpoint import (
                                    TaskCheckpoint, checkpoint_progress_phase)
                                from src.domains.runtime.engine.timeout_policy import (
                                    render_progress_snapshot_text)
                                _exec_phase = checkpoint_progress_phase(_tid) or "execution"
                                _snap = TaskCheckpoint(_tid).load() or {}
                                _ps_txt = render_progress_snapshot_text(
                                    _snap.get("progress_snapshot")) or ""
                            except Exception:
                                _ps_txt = ""
                            try:
                                from src.domains.runtime.engine.timeout_policy import (
                                    build_timeout_failure_message)
                                _to_msg = build_timeout_failure_message(
                                    t, task_timeout,
                                    attempts=_timeout_attempts,
                                    retries=_retry_max,
                                    snapshot_text=_ps_txt,
                                    phase=_exec_phase,
                                    timeout_reason=_timeout_reason,
                                    timeout_snapshot=_timeout_snapshot)
                            except Exception:
                                _to_msg = f"task timed out after {task_timeout}s"
                                if _timeout_attempts > 1:
                                    _to_msg += (f" (attempts: {_timeout_attempts}, "
                                                f"retries: {_retry_max})")
                                _to_msg += f", phase={_exec_phase}"
                                if _timeout_reason:
                                    _to_msg += f", timeout_reason={_timeout_reason}"
                                if _ps_txt:
                                    _to_msg += "\n" + _ps_txt
                            take_task_term_cause(_tid)
                            _timeout_diag = {
                                "error_code": "TASK_TIMEOUT",
                                "phase": _exec_phase,
                                "message": _to_msg,
                            }
                            from src.domains.runtime.engine.timeout_policy import (
                                TIMEOUT_SNAPSHOT_KEYS as _timeout_snapshot_keys,
                            )
                            for _k in _timeout_snapshot_keys:
                                if _timeout_snapshot.get(_k) is not None:
                                    _timeout_diag[_k] = _timeout_snapshot[_k]
                            await _do_report(
                                "failed", _to_msg, -1,
                                error_code="TASK_TIMEOUT",
                                task_errors=[_timeout_diag])
                        elif _result is None:
                            _eng = str(e or "").strip() or "unknown"
                            await _do_report(
                                "failed",
                                f"task produced no result (engine={_eng}, no output, "
                                f"no exit code reported)", -1)
                        elif isinstance(_result, dict) and "exit_code" in _result:
                            _exit = _result.get("exit_code", 0)
                            _text = _result.get("text", "")
                            _errs = _result.get("errors") or []
                            _self_reported_error = bool(_result.get("self_reported_error"))
                            _task_errors_report = _report_error_evidence(_result)
                            _session_exit_code = ""
                            if (not str(_result.get("oc_session_id") or "").strip()
                                    and _exit not in (0, None)
                                    and not (int(_result.get("text_count") or 0)
                                             + int(_result.get("tool_count") or 0))
                                    and not (_result.get("error_code") or "")):
                                from src.domains.runtime.agents.failure_info import (
                                    SESSION_START_PROCESS_EXITED,
                                    session_start_failure_entry)
                                _session_exit_code = SESSION_START_PROCESS_EXITED
                                _task_errors_report = list(_task_errors_report) + [
                                    session_start_failure_entry(
                                        _session_exit_code,
                                        f"engine exited rc={_exit} before session start")]
                            # Issue #6094 F2：执行结果携带的结构化终止原因机器字段
                            # （云沙箱静默超时等终止点）→ 转登记，供下方
                            # apply_term_cause_to_report 优先消费；文案推断退为兜底。
                            register_result_term_cause(_tid, _result)
                            if _exit == 0 and not _text and _errs:
                                await _do_report("failed", f"engine errors: {'; '.join(_errs[:3])}", _exit,
                                                 error_code=_session_exit_code,
                                                 task_errors=_task_errors_report)
                            elif _exit != 0 and not _text:
                                _stderr_hint = _failure_stderr_hint(_result)
                                _msg = f"engine exit_code={_exit}, errors: {'; '.join(_errs[:3])}"
                                if _stderr_hint and _stderr_hint not in _msg:
                                    _msg += f" | stderr: {_stderr_hint}"
                                elif not _errs:
                                    _msg += " (engine reported no error details; check worker logs)"
                                if _self_reported_error:
                                    _msg = apply_self_reported_error_to_report(
                                        _tid, _exit, _msg, _errs)
                                else:
                                    _msg = apply_term_cause_to_report(_tid, _exit, _msg, _errs)
                                await _do_report("failed", _msg, _exit,
                                                 error_code=_session_exit_code,
                                                 task_errors=_task_errors_report)
                            else:
                                if _self_reported_error:
                                    _text = apply_self_reported_error_to_report(
                                        _tid, _exit, _text, _errs)
                                else:
                                    _text = apply_term_cause_to_report(_tid, _exit, _text, _errs)
                                _write_denied = False
                                from src.domains.runtime.engine.delivery_verify import (
                                    is_pr_subscription_issue_id)
                                if ((t.get("agent_type") or "") == "coding"
                                        and not is_pr_subscription_issue_id(t.get("issue_id"))):
                                    try:
                                        from src.domains.runtime.engine.delivery_verify import (
                                            detect_codearts_write_denied)
                                        _wd = await asyncio.to_thread(
                                            detect_codearts_write_denied,
                                            _text, t.get("cwd") or "", e,
                                            since=(t.get("started_at") or ""))
                                        _write_denied = bool(_wd.get("denied"))
                                    except Exception as _wde:
                                        log.warning(f"task {_tid}: write-denied detection failed: {_wde}")
                                        _write_denied = False
                                await _do_report("completed", _text, _exit,
                                                 session_id=_result.get("oc_session_id", ""),
                                                 work_dir=t.get("cwd") or ".", engine=e,
                                                 task_errors=_task_errors_report,
                                                 write_denied=_write_denied)
                        else:
                            await _do_report(
                                "failed", _format_no_done_event_message(_result), -1)
                    except Exception as _ce:
                        log.warning(f"task {_tid} complete/fail callback error: {_ce}")

            async def _wrap(t=task, _tid=tid, s=sid, e=engine_by_rid.get(rid, "")):
                _my_token = str(active_run_tokens.get(_tid, "") or "")
                _my_key = (_tid, _my_token)
                try:
                    await _wrap_inner(t=t, _tid=_tid, s=s, e=e)
                finally:
                    if _my_key in _stale_tokens:
                        _stale_tokens.discard(_my_key)
                        log.info(f"task {_tid}: stale wrapper exit (run_token {_my_token} "
                                 f"superseded), keep current round state")
                    else:
                        active_sessions.discard(s)
                        active_tasks.pop(_tid, None)
                        active_task_objs.pop(_tid, None)
                        active_run_tokens.pop(_tid, None)
                        hermes_active_tids.discard(_tid)

            asyncio.create_task(_wrap())

        if _reregister_due:
            log.warning("runtime tags probe/claim hit RUNTIME_ID_MISSING this round — "
                        "forcing re-register to backfill the real runtime id")
            _imrc = await _reregister_cycle(
                client, installed, device_name, now=asyncio.get_running_loop().time(),
                last_reregister=last_reregister, last_fast_scan=last_fast_discover,
                cli_version=_read_local_worker_version(), force=True)
            if _imrc["did"] and _imrc["ok"]:
                _new_ids = _imrc["runtime_ids"]
                if _new_ids is not None:
                    runtime_ids[:] = _new_ids
                if _imrc["engine_by_rid"]:
                    engine_by_rid = _imrc["engine_by_rid"]
                installed = _imrc["installed"]
                last_reregister = _imrc["last_reregister"]
                last_fast_discover = _imrc["last_fast_scan"]
                prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)
            else:
                _id_backoff = min(30 * (2 ** max(0, heartbeat_fail_streak)), 300)
                log.warning(f"re-register for missing runtime id failed, "
                            f"backing off {_id_backoff:.0f}s")
                await asyncio.sleep(_id_backoff)

        if _credential_revoked.is_set():
            log.error("credential revoked by server (worker tasks aborted), exiting worker process")
            raise CredentialRevokedError("credential revoked")

        now = asyncio.get_running_loop().time()
        if now - last_heartbeat >= heartbeat_interval:
            _recent_logs = _collect_recent_logs()
            _metrics = _collect_worker_metrics()
            _metrics["busy_slots"] = min(len(active_sessions), int(max_concurrent))
            _metrics["max_concurrent"] = _effective_engine_cap()
            _probe_results = _collect_worker_probe_results()
            ok = await client.heartbeat(runtime_ids, log_lines=_recent_logs, metrics=_metrics, probe_results=_probe_results,
                                        upgrading=_worker_upgrading(), upgrade_status=_get_upgrade_status())
            _absorb_wake_claims(ok)
            if ok is not None and ok.get("status") == "ok":
                if _recent_logs and _heartbeat_logs_accepted(ok):
                    _ack_sent_logs(_recent_logs)
                heartbeat_fail_streak = 0
                log.debug(f"heartbeat ok, ids={runtime_ids}")
                try:
                    _corr = ok.get("corrected_max_concurrent")
                    if _corr is not None and int(_corr) > 0:
                        _corr_int = max(2, int(_corr))
                        _server_engine_cap = _corr_int
                        _total_cap = _corr_int * max(1, len(runtime_ids or []))
                        if _total_cap < int(max_concurrent):
                            log.warning(
                                f"max_concurrent corrected by server: per_engine="
                                f"{_effective_engine_cap()} total={max_concurrent} -> "
                                f"{_total_cap}")
                            max_concurrent = _total_cap
                        try:
                            client.worker_max_concurrent_report = _effective_engine_cap()
                        except Exception as _cre:
                            log.debug(f"worker max_concurrent report sync skipped: {_cre}")
                except (TypeError, ValueError) as _ce:
                    log.debug(f"max_concurrent correction ignored: {_ce}")
                if _probe_results:
                    _mark_probe_fingerprint_sent(_probe_results)
                cancelled_tasks = ok.get("cancelled_tasks", [])
                if cancelled_tasks:
                    for _tid in cancelled_tasks:
                        if _tid in active_tasks:
                            _sid = active_tasks[_tid]
                            _task = active_task_objs.get(_tid)
                            log.warning(f"heartbeat: task {_tid} cancelled, killing engine")
                            if _task:
                                _abort_usage_collector(_task)
                                _kill_stale_engine(_task, _backend_for_engine(_task.get("_engine_name", "")))
                            active_sessions.discard(_sid)
                            active_tasks.pop(_tid, None)
                            active_task_objs.pop(_tid, None)
            else:
                heartbeat_fail_streak += 1
                if heartbeat_fail_streak >= HEARTBEAT_FAIL_THRESHOLD or \
                        client.heartbeat_offline(HEARTBEAT_FAIL_THRESHOLD):
                    log.warning(
                        f"heartbeat failed (streak={heartbeat_fail_streak}/{HEARTBEAT_FAIL_THRESHOLD}, "
                        f"client_streak={client.heartbeat_fail_streak}, "
                        f"consecutive_failures={client.consecutive_failures}), resetting session")
                    await client.reset_session()
                    _hb_session_just_reset = True
                else:
                    log.debug(f"heartbeat failed (streak={heartbeat_fail_streak}/{HEARTBEAT_FAIL_THRESHOLD}), will retry")
            last_heartbeat = now

            if heartbeat_fail_streak >= HEARTBEAT_FAIL_THRESHOLD or \
                    client.heartbeat_offline(HEARTBEAT_FAIL_THRESHOLD):
                log.warning(f"heartbeat failed {heartbeat_fail_streak} times in a row, triggering re-register")
                log.warning("runtime_reregister_event: " + json.dumps({
                    "event": "reregister_trigger", "reason": "heartbeat_expired",
                    "heartbeat_fail_streak": heartbeat_fail_streak}))
                metrics_reregister("reregister_trigger", trigger="heartbeat_expired")
                _hbrc = await _reregister_cycle(
                    client, installed, device_name, now=asyncio.get_running_loop().time(),
                    last_reregister=last_reregister, last_fast_scan=last_fast_discover,
                    cli_version=_read_local_worker_version(), force=True)
                if _hbrc["ok"]:
                    _new_ids = _hbrc["runtime_ids"]
                    if _new_ids is not None:
                        runtime_ids[:] = _new_ids
                    if _hbrc["engine_by_rid"]:
                        engine_by_rid = _hbrc["engine_by_rid"]
                    installed = _hbrc["installed"]
                    heartbeat_fail_streak = 0
                    last_reregister = _hbrc["last_reregister"]
                    last_fast_discover = _hbrc["last_fast_scan"]
                    prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)
                else:
                    backoff = min(30 * (2 ** (heartbeat_fail_streak - HEARTBEAT_FAIL_THRESHOLD)), 300)
                    log.warning(f"re-register failed, backing off {backoff:.0f}s")
                    await asyncio.sleep(backoff)

            if ok is not None and ok.get("status") == "ok":
                _latest = ok.get("latest_version", "")
                if now - last_version_check >= VERSION_CHECK_INTERVAL or not _local_ver_cached:
                    last_version_check = now
                    if not _local_ver_cached:
                        _local_ver_cached = _read_local_worker_version()
                    _local_ver = _local_ver_cached
                    _latest_n = _normalize_worker_version(_latest)
                    _local_n = _normalize_worker_version(_local_ver)
                    if _latest_n and _latest_n != _local_n:
                        if not pending_upgrade:
                            log.info(f"Version mismatch: local={_local_ver} "
                                     f"server={_latest}, will upgrade when idle")
                        pending_upgrade = True
                        upgrade_target_version = _latest
                    elif _latest_n:
                        if pending_upgrade and _latest_n == _local_n:
                            pending_upgrade = False
                            log.info("Version now matches, clearing pending_upgrade")
                    else:
                        if pending_upgrade:
                            pending_upgrade = False
                            log.info("Auto-upgrade disabled by server (empty latest_version), "
                                     "clearing pending_upgrade")
            elif _hb_session_just_reset:
                _hb_session_just_reset = False
                if now - last_version_check >= VERSION_CHECK_INTERVAL or not _local_ver_cached:
                    last_version_check = now
                    if not _local_ver_cached:
                        _local_ver_cached = _read_local_worker_version()
                    _local_ver = _local_ver_cached
                    try:
                        _latest = await client.latest_version()
                    except CredentialRevokedError:
                        raise
                    except Exception:
                        _latest = ""
                    _latest_n = _normalize_worker_version(_latest)
                    _local_n = _normalize_worker_version(_local_ver)
                    if _latest_n and _latest_n != _local_n:
                        if not pending_upgrade:
                            log.info(f"Version mismatch (heartbeat failing, via latest_version): "
                                     f"local={_local_ver} server={_latest}, will upgrade when idle")
                        pending_upgrade = True
                        upgrade_target_version = _latest
                    elif _latest_n and pending_upgrade and _latest_n == _local_n:
                        pending_upgrade = False
                        log.info("Version now matches (heartbeat failing), clearing pending_upgrade")

        _zombie_threshold = _env_float("RUNTIME_ZOMBIE_TASK_THRESHOLD", 30 * 60)
        if active_tasks:
            _znow = asyncio.get_running_loop().time()
            _zombie_tids = []
            for _ztid, _zsid in list(active_tasks.items()):
                _zt = active_task_objs.get(_ztid)
                if not _zt:
                    continue
                _claim_t = _zt.get("_claim_time", 0)
                if _claim_t and (_znow - _claim_t) >= _zombie_threshold:
                    try:
                        _zstate = await client.get_task_state(_ztid)
                    except Exception:
                        _zstate = ""
                    if _zstate in ("failed", "cancelled", "completed", "not_found"):
                        _zombie_tids.append((_ztid, _zsid, _zstate))
            for _ztid, _zsid, _zstate in _zombie_tids:
                active_sessions.discard(_zsid)
                active_tasks.pop(_ztid, None)
                active_run_tokens.pop(_ztid, None)
                hermes_active_tids.discard(_ztid)
                _zt = active_task_objs.pop(_ztid, None)
                if _zt:
                    _abort_usage_collector(_zt)
                    _backend = _backend_for_engine(_zt.get("_engine_name") or "")
                    try:
                        _kill_stale_engine(_zt, _backend)
                    except Exception:
                        pass
                log.warning(f"zombie reclamation: tid={_ztid} sid={_zsid} state={_zstate}, "
                            f"removed from active_tasks")

        if pending_upgrade and not active_tasks:
            _now = asyncio.get_running_loop().time()
            _backoff = min(UPGRADE_BACKOFF_BASE * (2 ** upgrade_fail_count), UPGRADE_BACKOFF_MAX)
            if _now - last_upgrade_attempt >= _backoff:
                last_upgrade_attempt = _now
                if upgrade_fail_count == 0:
                    import random as _rand
                    _jitter = _rand.uniform(0, 60)
                    log.info(f"Auto-upgrade to {upgrade_target_version} "
                             f"(attempt {upgrade_fail_count + 1}), "
                             f"jitter {_jitter:.0f}s to stagger downloads")
                    await asyncio.sleep(_jitter)
                else:
                    log.info(f"Starting auto-upgrade to {upgrade_target_version} "
                             f"(attempt {upgrade_fail_count + 1})")
                _upgrade_status["state"] = "pending"
                _upgrade_status["attempt"] = upgrade_fail_count + 1
                _upgrade_status["target_version"] = upgrade_target_version or ""
                _upgrade_ok = await _perform_upgrade(
                    os.environ.get("RUNTIME_SERVER_URL", ""),
                    os.environ.get("RUNTIME_TOKEN", ""),
                    os.environ.get("RUNTIME_DEVICE_NAME", ""),
                    current_version=_read_local_worker_version(),
                    target_version=upgrade_target_version or "",
                    attempt=upgrade_fail_count + 1,
                    upgrade_state=_upgrade_status,
                )
                if not _upgrade_ok:
                    upgrade_fail_count += 1
                    if upgrade_fail_count >= UPGRADE_MAX_RETRIES:
                        pending_upgrade = False
                        _upgrade_status["state"] = "failed"
                        log.warning(f"Auto-upgrade gave up after {upgrade_fail_count} failures, "
                                    f"will retry on next version check ({VERSION_CHECK_INTERVAL:.0f}s)")
                    else:
                        _next = min(UPGRADE_BACKOFF_BASE * (2 ** upgrade_fail_count), UPGRADE_BACKOFF_MAX)
                        _upgrade_status["state"] = "backoff"
                        log.warning(f"Auto-upgrade failed (count={upgrade_fail_count}/{UPGRADE_MAX_RETRIES}), "
                                    f"will retry in {_next:.0f}s")
                else:
                    pending_upgrade = False
                    upgrade_fail_count = 0
                    _upgrade_status["state"] = "succeeded"
                    log.info("Auto-upgrade: install succeeded, clearing pending_upgrade")

        _watchdog_interval = _env_float("RUNTIME_SID_WATCHDOG_INTERVAL", 60)
        if active_tasks and now - _sid_watchdog_last >= _watchdog_interval:
            _sid_watchdog_last = now
            _ghost_tids = []
            for _tid, _sid in list(active_tasks.items()):
                try:
                    _state = await client.get_task_state(_tid)
                except Exception:
                    _state = ""
                if _state in ("failed", "cancelled", "completed", "not_found", "queued") and _state:
                    _ghost_tids.append((_tid, _sid, _state))
                elif not _state:
                    pass
            for _tid, _sid, _state in _ghost_tids:
                active_sessions.discard(_sid)
                active_tasks.pop(_tid, None)
                active_run_tokens.pop(_tid, None)
                hermes_active_tids.discard(_tid)
                _task = active_task_objs.pop(_tid, None)
                if _task:
                    _abort_usage_collector(_task)
                    _backend = _backend_for_engine(_task.get("_engine_name") or "")
                    try:
                        record_task_term_cause(
                            _tid,
                            "user_cancel" if _state == "cancelled" else "task_timeout",
                            f"sid watchdog, server status={_state}")
                        _kill_stale_engine(_task, _backend)
                        log.warning(f"sid watchdog: killed engine for ghost tid={_tid} sid={_sid} (server status={_state}, backend={_backend})")
                    except Exception as _ke:
                        log.warning(f"sid watchdog: kill engine failed for tid={_tid}: {_ke}")
                else:
                    log.warning(f"sid watchdog: cleaned ghost tid={_tid} sid={_sid} (server status={_state}, no task obj for kill)")

        if _busy_this_round:
            _idle_interval = max(0.0, float(poll_interval or 0)) * 2
        else:
            _idle_interval = _claim_idle_interval(_claimed_any or _capacity_skipped, poll_interval)
        _idle_elapsed = asyncio.get_running_loop().time() - _round_t0
        _idle_sleep = max(0.0, _idle_interval - _idle_elapsed)
        if _wake_event.is_set():
            _wake_event.clear()
        elif _idle_sleep > 0:
            try:
                await asyncio.wait_for(
                    _wake_event.wait(),
                    timeout=_idle_sleep + random.uniform(0, poll_interval * 0.3))
            except asyncio.TimeoutError:
                pass
            _wake_event.clear()


def _read_local_worker_version() -> str:
    from src.domains.runtime.engine.os_adapter import version_file
    if os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip():
        _inst_vp = os.path.join(os.getcwd(), "etc", "worker.version")
        try:
            with open(_inst_vp, "r", encoding="utf-8") as f:
                got = f.read().strip()
            if got:
                return got
        except Exception:
            pass
    vp = version_file()
    try:
        with open(vp, "r", encoding="utf-8") as f:
            got = f.read().strip()
        if got:
            return got
    except Exception:
        pass
    for cand in (os.path.join(os.getcwd(), "VERSION"),):
        try:
            with open(cand, "r", encoding="utf-8") as f:
                got = f.read().strip()
            if got:
                log.warning(f"worker.version missing/empty, falling back to {cand}: {got}")
                return got
        except Exception:
            continue
    return ""


def _normalize_worker_version(ver: str) -> str:
    if not ver or not isinstance(ver, str):
        return ""
    ver = ver.strip()
    ver = re.split(r'-w[a-f0-9]+-p[a-f0-9]+', ver, maxsplit=1)[0]
    if ver.startswith("h-") and len(ver) > 14:
        ver = "h-" + ver[2:14]
    return ver


_UPGRADE_INSTALL_TIMEOUT_ENV = "RUNTIME_UPGRADE_INSTALL_TIMEOUT"
_UPGRADE_INSTALL_TIMEOUT_DEFAULT = 600.0
_UPGRADE_INSTALL_TIMEOUT_MIN = 60.0
_UPGRADE_INSTALL_TIMEOUT_MAX = 7200.0


def _upgrade_install_timeout() -> float:
    """安装脚本执行超时（秒）。

    默认 600s 保持既有行为；`RUNTIME_UPGRADE_INSTALL_TIMEOUT` 供包体大、带宽低的网络
    调高——超时被 kill 时包只下到一半，自动升级在该网络下必然失败。非数字或越界只告警
    并回落默认值，避免误配成 0/负数把升级路径彻底堵死。
    """
    raw = (os.environ.get(_UPGRADE_INSTALL_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _UPGRADE_INSTALL_TIMEOUT_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        log.warning(f"{_UPGRADE_INSTALL_TIMEOUT_ENV}={raw!r} is not numeric; "
                    f"using default {_UPGRADE_INSTALL_TIMEOUT_DEFAULT:.0f}s")
        return _UPGRADE_INSTALL_TIMEOUT_DEFAULT
    if not (_UPGRADE_INSTALL_TIMEOUT_MIN <= val <= _UPGRADE_INSTALL_TIMEOUT_MAX):
        log.warning(f"{_UPGRADE_INSTALL_TIMEOUT_ENV}={raw!r} outside "
                    f"[{_UPGRADE_INSTALL_TIMEOUT_MIN:.0f}, {_UPGRADE_INSTALL_TIMEOUT_MAX:.0f}]; "
                    f"using default {_UPGRADE_INSTALL_TIMEOUT_DEFAULT:.0f}s")
        return _UPGRADE_INSTALL_TIMEOUT_DEFAULT
    return val


_upgrade_status: dict = {
    "state": "idle",
    "attempt": 0,
    "http_status": None,
    "target_version": "",
    "error_class": "",
    "last_error": "",
}


def _get_upgrade_status() -> dict:
    return dict(_upgrade_status)


def _sanitize_upgrade_url(url: str) -> str:
    """Strip query string, fragment, and userinfo from upgrade URLs before logging."""
    if not url:
        return ""
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except Exception:
        return str(url).split("?", 1)[0].split("#", 1)[0]


def _classify_upgrade_http_error(http_code: int | None, returncode: int) -> str:
    if http_code is not None and 400 <= http_code < 500 and http_code not in (408, 429):
        return "permanent_4xx"
    if returncode != 0 or http_code is None or http_code >= 500 or http_code in (408, 429):
        return "transient"
    return ""


async def _perform_upgrade(
    server: str,
    token: str,
    device_name: str = "",
    *,
    current_version: str = "",
    target_version: str = "",
    attempt: int = 1,
    upgrade_state: dict | None = None,
) -> bool:
    import platform as _platform
    import subprocess, tempfile, sys as _sys
    state_out = upgrade_state if upgrade_state is not None else _upgrade_status
    if not server or not token:
        log.error("Auto-upgrade: missing server or token, skipping upgrade")
        state_out.update({"state": "failed", "error_class": "missing_config", "last_error": "missing server or token"})
        return False

    _install_timeout = _upgrade_install_timeout()
    _install_dir = _own_install_dir()
    _os_name = _platform.system() or _sys.platform
    _arch = _platform.machine() or "unknown"
    _cur_ver = current_version or _read_local_worker_version() or "unknown"
    _tgt_ver = target_version or "unknown"

    is_win = _sys.platform == "win32"
    if is_win:
        install_script_url = f"{server.rstrip('/')}/api/runtime/install.ps1"
        suffix = ".ps1"
    else:
        install_script_url = f"{server.rstrip('/')}/api/runtime/install"
        suffix = ".sh"
    safe_url = _sanitize_upgrade_url(install_script_url)
    state_out.update({
        "state": "downloading",
        "attempt": attempt,
        "http_status": None,
        "target_version": _tgt_ver,
        "error_class": "",
        "last_error": "",
    })

    from src.domains.runtime.agents.termination_attribution import (
        begin_upgrade_window, end_upgrade_window)
    begin_upgrade_window()
    from src.kernel.upgrade_trust import (
        ca_bundle_path, curl_tls_args, expected_sha256 as _trust_sha256,
        insecure_tls_allowed, verify_sha256_file,
    )
    _ca = ca_bundle_path()
    _insecure = insecure_tls_allowed()
    _curl_tls = curl_tls_args()

    fd, tmp_script = tempfile.mkstemp(suffix=suffix)
    try:
        os.close(fd)

        http_code: int | None = None
        if is_win:
            r = await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-Command",
                 f"Invoke-WebRequest -Uri '{install_script_url}' -OutFile '{tmp_script}' -UseBasicParsing"],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30
            )
            try:
                with open(tmp_script, "rb") as f:
                    raw = f.read()
                if not raw.startswith(b"\xef\xbb\xbf"):
                    with open(tmp_script, "wb") as f:
                        f.write(b"\xef\xbb\xbf" + raw)
            except Exception:
                pass
            download_ok = (r.returncode == 0)
        else:
            # Issue #6647: avoid -f so curl reports the exact HTTP status code on 404/5xx.
            r = await asyncio.to_thread(
                subprocess.run,
                ["curl", "-sS", "-L", "--connect-timeout", "15",
                 "-o", tmp_script, "-w", "%{http_code}"] + _curl_tls + [install_script_url],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30
            )
            raw_code = r.stdout.strip() if isinstance(getattr(r, "stdout", None), str) else ""
            if len(raw_code) == 3 and raw_code.isdigit():
                http_code = int(raw_code)
                if raw_code == "000":
                    download_ok = False
                else:
                    download_ok = (r.returncode == 0 and 200 <= http_code < 300)
            else:
                download_ok = (r.returncode == 0)

        if not download_ok:
            failure_class = _classify_upgrade_http_error(http_code, r.returncode)
            err_tail = (r.stderr or "").strip()[-300:]
            log.error(
                f"Auto-upgrade: download install script failed: "
                f"url={safe_url} http={http_code if http_code is not None else '000'} "
                f"class={failure_class} current={_cur_ver} target={_tgt_ver} "
                f"os={_os_name} arch={_arch} install_dir={_install_dir} "
                f"attempt={attempt} err={err_tail}; keeping current version"
            )
            state_out.update({
                "state": "failed",
                "http_status": http_code,
                "error_class": failure_class,
                "last_error": f"http={http_code} {err_tail}".strip(),
            })
            return False

        _expect = _trust_sha256("CLOUD_WORKER_UPGRADE_INSTALL_SHA256")
        if _expect:
            _matched, _actual = verify_sha256_file(tmp_script, _expect)
            if not _matched:
                log.error(
                    f"Auto-upgrade: install script sha256 mismatch: "
                    f"url={safe_url} current={_cur_ver} target={_tgt_ver} "
                    f"os={_os_name} arch={_arch} install_dir={_install_dir} "
                    f"expected={_expect} actual={_actual}; keeping current version"
                )
                state_out.update({
                    "state": "failed",
                    "http_status": http_code,
                    "error_class": "checksum_mismatch",
                    "last_error": f"sha256 mismatch expected={_expect} actual={_actual}",
                })
                return False
            log.info("Auto-upgrade: install script sha256 verified")

        state_out.update({"state": "installing", "http_status": http_code})
        _install_has_version = os.path.isfile(os.path.join(_install_dir, "VERSION"))

        _upgrade_env = strip_keyring_local_admin_env()
        _upgrade_env["TOKEN"] = token
        if _ca:
            _upgrade_env["CURL_CA_BUNDLE"] = _ca
            _upgrade_env["SSL_CERT_FILE"] = _ca
        elif _insecure:
            _upgrade_env["CURL_CA_BUNDLE"] = ""
        _upgrade_env.pop("RUNTIME_MAX_CONCURRENT_TASKS", None)

        if is_win:
            log.info(f"Auto-upgrade: running install-worker.ps1 "
                     f"(dir={_install_dir}, timeout={_install_timeout:.0f}s)")
            result = await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", tmp_script,
                 "-Token", token, "-Server", server] + (["-Dir", _install_dir] if _install_has_version else [])
                + (["-Device", device_name] if device_name else []),
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=_install_timeout, env=_upgrade_env
            )
        else:
            log.info(f"Auto-upgrade: running install-worker.sh "
                     f"(dir={_install_dir}, timeout={_install_timeout:.0f}s)")
            result = await asyncio.to_thread(
                subprocess.run,
                ["bash", tmp_script, "--server", server] + (["--dir", _install_dir] if _install_has_version else [])
                + (["--device", device_name] if device_name else []),
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=_install_timeout, env=_upgrade_env
            )

        if result.returncode == 0:
            log.info(f"Auto-upgrade: install script succeeded (rc=0), waiting for restart")
            return True
        log.error(f"Auto-upgrade: install script failed rc={result.returncode}: stderr={result.stderr[-500:]}")
        return False
    except subprocess.TimeoutExpired:
        log.error(f"Auto-upgrade: install script timed out ({_install_timeout:.0f}s)")
        return False
    except Exception as e:
        log.error(f"Auto-upgrade failed: {e}")
        return False
    finally:
        try:
            if os.path.exists(tmp_script):
                os.unlink(tmp_script)
        except Exception:
            pass
        end_upgrade_window()


def _check_opencode_api_keys():
    oc_path = os.path.expanduser("~/.config/opencode/opencode.json")
    if not os.path.isfile(oc_path):
        return
    try:
        with open(oc_path, encoding="utf-8") as f:
            raw = f.read()
    except Exception:
        return
    env_refs = set(re.findall(r'\{env:([A-Z_][A-Z0-9_]*)\}', raw))
    if not env_refs:
        return
    missing = [name for name in env_refs if not os.environ.get(name)]
    if not missing:
        log.info(f"opencode.json API key 环境变量检查通过: {', '.join(sorted(env_refs))}")
        return
    log.warning(
        f"⚠ opencode.json 引用了 {len(missing)} 个环境变量但 runtime.env 中缺失: "
        f"{', '.join(sorted(missing))}"
    )
    log.warning(
        "  所有模型调用将返回 'Unauthorized: API key is required'，任务会秒级失败。"
    )
    log.warning(
        "  修复方法（任选一）:"
    )
    from src.domains.runtime.engine.os_adapter import is_windows
    if is_windows():
        log.warning(
            "  ① 追加 key 到 runtime.env: "
            f"Add-Content $HOME\\.grape\\runtime.env '{missing[0]}=<your-key>'; restart-worker"
        )
        log.warning(
            "  ② 重装时传入 key: $env:" + "='xxx'; $env:".join(missing) +
            "='xxx'; irm <server>/api/runtime/install.ps1 | iex"
        )
    else:
        log.warning(
            "  ① 追加 key 到 runtime.env: "
            f"echo '{missing[0]}=<your-key>' >> /etc/grape/runtime.env && systemctl restart runtime-agent"
        )
        log.warning(
            "  ② 重装时传入 key: export " + "=xxx ".join(missing) +
            "=xxx && curl -sSL <server>/api/runtime/install | bash -s -- --token <token>"
        )



def _check_opencode_model_alignment():
    for _engine in ("opencode", "hermes"):
        _check_one_engine_model_alignment(_engine)


def _check_one_engine_model_alignment(engine_name: str):
    try:
        from src.domains.runtime.engine.registry import validate_registration_model
        res = validate_registration_model(engine_name)
    except Exception as e:
        log.warning(f"[model-check] {engine_name} 模型校验执行失败（跳过）：{e}")
        return
    status = res.get("status")
    message = str(res.get("message") or "")
    if status == "misaligned":
        log.error(f"[model-check] 配置模型名不在网关可用列表，{engine_name} 将拒绝健康注册（仅该引擎）：{message}")
        if engine_name.startswith("opencode"):
            log.error("[model-check] 修复：把 ~/.config/opencode/opencode.json 的 model/provider "
                      "改为可用列表中的模型，或换用覆盖该模型的 key")
        else:
            log.error("[model-check] 修复：把 ~/.hermes/config.yaml 的 model.default / "
                      "model_aliases / custom_providers 改为可用列表中的模型，或换用覆盖该模型的 key")
    elif status == "unreachable":
        log.warning(f"[model-check] {message}")
    elif status == "ok":
        log.info(f"[model-check] {message}")
    else:
        log.info(f"[model-check] {engine_name} 模型校验跳过：{message}")


def _start_cli_version_check(log_sink=None):
    say = log_sink or (lambda m: log.warning(m))

    def _run():
        try:
            from src.domains.runtime.engine.cli_version_guard import check as _cli_version_check
            _py = "%d.%d.%d" % sys.version_info[:3]
            out = _cli_version_check(log=say, python_version=_py)
            if out.get("status") == "ok":
                log.info(f"grape CLI version check ok: {out.get('version')}")
        except Exception as e:
            log.warning(f"grape CLI version check failed (non-blocking): {e}")

    t = _threading.Thread(target=_run, name="grape-cli-version-check", daemon=True)
    t.start()
    return t


def _start_cli_env_check(log_sink=None):
    say = log_sink or (lambda m: log.warning(m))
    try:
        from src.domains.runtime.engine.cli_env_guard import strip_process_env
        strip_process_env(log=say)
    except Exception as e:
        log.warning(f"grape CLI python env sanitize failed (non-blocking): {e}")

    def _run():
        try:
            from src.domains.runtime.engine.cli_env_guard import check as _cli_env_check
            out = _cli_env_check(log=say)
            if out.get("status") == "ok":
                log.info("grape CLI python env check ok")
            elif out.get("status") == "unknown":
                log.info(f"grape CLI python env check skipped: {out.get('detail')}")
        except Exception as e:
            log.warning(f"grape CLI python env check failed (non-blocking): {e}")

    t = _threading.Thread(target=_run, name="grape-cli-env-check", daemon=True)
    t.start()
    return t


def _ensure_policy_manager_or_exit():
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        ensure_policy_manager()
        log.info("policy manager initialized (non-Null)")
    except Exception as _pe:
        log.error("policy manager init failed (fail-closed): %s", type(_pe).__name__)
        raise SystemExit(1)


def _start_jq_check(log_sink=None):
    """Issue #6422：运行时 jq 可用性自检，返回探活线程。

    - 技能链路普遍以 `jq -r` 取字段；运行时镜像可能是仅 `exit 3` 的占位桩，
      非零退出未上报 → 链路静默取空（PR_HEAD 为空 → fetch invalid refspec）。
    - 实测 `jq --version` + 一次最小取值，不可用时打印显式告警（含退出码与修复建议）。
    - 探活起子进程，走 daemon 线程不占启动关键路径；warn-only，不阻断 worker 启动。
    """
    say = log_sink or (lambda m: log.warning(m))

    def _run():
        try:
            from src.domains.runtime.engine.jq_guard import check as _jq_check
            out = _jq_check(log=say)
            if out.get("status") == "ok":
                log.info(f"jq runtime check ok: {out.get('version')}")
        except Exception as e:  # 任何异常都不得影响 worker 启动
            log.warning(f"jq runtime check failed (non-blocking): {e}")

    t = _threading.Thread(target=_run, name="jq-runtime-check", daemon=True)
    t.start()
    return t


def main():
    if sys.platform == "win32":
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    from src.domains.runtime.engine.os_adapter import kill_existing_worker, pid_file, config_dir
    try:
        _killed = kill_existing_worker()
        if _killed:
            log.warning("Killed existing worker process (single-instance protection)")
    except Exception as _ke:
        log.warning(f"kill_existing_worker failed: {_ke}")
    try:
        _cfg_dir = config_dir()
        os.makedirs(_cfg_dir, exist_ok=True)
        with open(pid_file(), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.usage_collect import sweep_dead_snapshots
        _swept = sweep_dead_snapshots()
        if _swept:
            log.info(f"usage snapshot sweep removed {_swept} dead-owner snapshot(s)")
    except Exception as _sweep_e:
        log.warning(f"usage snapshot sweep failed: {_sweep_e}")

    token = os.environ.get("RUNTIME_TOKEN", "")
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    poll = _env_float("RUNTIME_POLL_INTERVAL", 3)
    heartbeat = _env_float("RUNTIME_HEARTBEAT_INTERVAL", 15)
    from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_mc
    max_concurrent = _resolve_mc()

    if not token:
        print("RUNTIME_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    # Issue #4758：启动级严格归一（systemd ExecStart 直跑本模块也覆盖）。与
    # start-worker.sh 同口径：仅 GRAPE_AUTH_FILE 时导出 GRAPE_SESSION_TOKEN；
    # 文件缺失/为空明确报错并以 78 退出，发生在联网/干活之前。
    from src.domains.runtime.engine.session_token_env import (
        boot_normalize_session_token_env as _boot_norm_session_token,
    )
    _boot_norm_session_token(os.environ)

    _credential_block_marker = _startup_credential_guard(token)

    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-runtime")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")

    _ensure_policy_manager_or_exit()

    _check_opencode_api_keys()
    _check_opencode_model_alignment()
    try:
        from src.domains.runtime.engine.env_extra_security import warn_static_ov_conf_once
        warn_static_ov_conf_once()
    except Exception:
        pass
    _start_cli_env_check(log_sink=lambda m: log.warning(m))
    # 运行时 jq 可用性自检：镜像内 jq 为 exit-3 占位桩时技能链路
    # `jq -r` 静默取空；启动期实测并在不可用时显式告警（warn-only，不阻断启动）。
    _start_jq_check(log_sink=lambda m: log.warning(m))
    _start_cli_version_check()
    try:
        from src.domains.runtime.engine.dependency_check import (
            ensure_lock_store_health as _ensure_lock_store_health,
        )
        _ls_res = _ensure_lock_store_health(
            log_sink=lambda m: log.warning(m), attempt_repair=True)
        _ls_status = str(_ls_res.get("status") or "unknown")
        if _ls_res.get("ok") and _ls_status == "writable":
            log.info(f"lock store health: status={_ls_status} "
                     f"path={_ls_res.get('lock_store_path') or '-'}")
        else:
            _ls_diag = _ls_res.get("diagnostic") or {}
            log.warning(f"lock store health warning: status={_ls_status} "
                        f"path={_ls_res.get('lock_store_path') or '-'} "
                        f"repair={_ls_diag.get('repair_action') or '-'}")
    except Exception as _lse:
        log.warning(f"lock store startup health check failed: {_lse}")

    try:
        from src.domains.runtime.engine.contract_guard import (GUARD_DISABLE_ENV, http_alert_sink,
                                                        run_startup_check)
        if (os.environ.get(GUARD_DISABLE_ENV, "") or "").strip().lower() not in ("1", "true", "yes"):
            _guard = run_startup_check(log=lambda m: log.warning(m),
                                       alert_sink=http_alert_sink(base_url=server, token=token))
            if _guard.get("status") == "rebuilt":
                log.info(f"contract guard: {_guard.get('detail')}")
    except Exception as _ge:
        log.warning(f"contract guard startup check failed: {_ge}")

    from src.domains.runtime.engine.isolated_pidns import run_startup_gate
    run_startup_gate(log)

    import shutil as _sh
    from src.domains.runtime.engine.os_adapter import is_windows, codearts_tasks_dir as _os_codearts_dir
    _codearts_tasks_dir = os.environ.get("CODEARTS_TASKS_DIR", _os_codearts_dir())
    if is_windows():
        try:
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"created codearts tasks dir: {_codearts_tasks_dir}")
        except Exception as e:
            _codearts_tasks_dir = os.path.join(os.path.expanduser("~"), ".cache", "codearts-tasks")
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"codearts tasks dir fallback: {_codearts_tasks_dir}")
    else:
        try:
            if not os.path.isdir(_codearts_tasks_dir):
                os.makedirs(_codearts_tasks_dir, exist_ok=True)
                try:
                    os.chmod(_codearts_tasks_dir, 0o1777)
                except PermissionError:
                    pass
                log.info(f"created codearts tasks dir: {_codearts_tasks_dir}")
        except PermissionError:
            _codearts_tasks_dir = os.path.expanduser("~/.cache/codearts-tasks")
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"codearts tasks dir fallback (no /var/cache access): {_codearts_tasks_dir}")

    from src.domains.runtime.engine.client import RuntimeClient

    async def _amain():
        nonlocal max_concurrent
        client = RuntimeClient(server, token)
        if _credential_block_marker:
            try:
                await _wait_for_credential_reset(client, _credential_block_marker)
            except CredentialRevokedError:
                _retire_revoked_credential("whoami 401 while waiting for credential reset")
                print("RUNTIME_TOKEN revoked (whoami 401), worker exiting. "
                      "Reinstall with a new credential to rejoin.", file=sys.stderr)
                log.error("credential revoked while waiting for reset, exiting (code 42)")
                raise SystemExit(42)
            _clear_credential_terminal()

        try:
            latest = await client.latest_version()
            local = _read_local_worker_version()
            if latest and local and _normalize_worker_version(latest) != _normalize_worker_version(local):
                from src.domains.runtime.engine.os_adapter import is_windows
                if is_windows():
                    log.warning(f"Worker 包版本不一致: 本地={local} 服务端={latest}，"
                                f"请重新执行一键安装命令升级: irm {server}/api/runtime/install.ps1 | iex")
                else:
                    log.warning(f"Worker 包版本不一致: 本地={local} 服务端={latest}，"
                                f"请重新执行一键安装命令升级: curl -sSL {server}/api/runtime/install | bash -s -- --token <token>")
        except Exception as e:
            log.warning(f"Worker 版本自检失败: {e}")

        runtimes = _discover_local_runtimes()
        installed = [r for r in runtimes if r.get("installed")]
        if not installed:
            log.info("No engines installed locally yet, registering with empty engine list "
                     "(install engines later, e.g. `npm install -g opencode-ai`; "
                     "they will auto-register without worker restart)")
        device = os.environ.get("RUNTIME_DEVICE_NAME", "")
        if not device:
            from src.domains.runtime.engine.os_adapter import hostname as _hostname
            device = _hostname()
        _local_skills = _scan_local_skills()
        _touch_liveness_heartbeat()
        try:
            client.worker_spec_report = str(_collect_worker_metrics().get("spec") or "")
            client.worker_max_concurrent_report = _shard_max_concurrent(
                max_concurrent, max(1, len(installed)))
        except Exception as _wcr_e:
            log.debug(f"worker concurrency report build skipped: {_wcr_e}")
        try:
            ids, probe_url = await _register_with_credential_retry(
                client, installed, device_name=device,
                cli_version=_read_local_worker_version(),
                local_skills=_local_skills)
        except CredentialRevokedError:
            _startup_err = getattr(client, "last_http_error", None) or {}
            try:
                _startup_status = int(_startup_err.get("status") or 0)
            except (TypeError, ValueError):
                _startup_status = 0
            _startup_reason = ("403 credential rejected (startup register)"
                               if _startup_status == 403
                               else "401 credential revoked (startup register)")
            _note_credential_invalid(client, device, installed,
                                     reason=_startup_reason)
            _retire_revoked_credential(_startup_reason)
            print("RUNTIME_TOKEN rejected (revoked or invalid), worker exiting. "
                  "Reinstall with a new credential to rejoin.", file=sys.stderr)
            log.error("register 401: credential revoked/invalid, exiting (code 42)")
            raise SystemExit(42)
        if _register_failed(ids, installed):
            log.error("Register failed (check RUNTIME_TOKEN / server URL)")
            return
        try:
            _reg_corr = getattr(client, "last_register_correction", None)
            if _reg_corr is not None and int(_reg_corr) > 0:
                _reg_cap = max(2, int(_reg_corr))
                _reg_total = _reg_cap * max(1, len(ids or []))
                if _reg_total < int(max_concurrent):
                    log.warning(
                        f"max_concurrent corrected by server at register: "
                        f"total={max_concurrent} -> {_reg_total}")
                    max_concurrent = _reg_total
        except (TypeError, ValueError) as _rce:
            log.debug(f"register max_concurrent correction ignored: {_rce}")
        _clear_credential_terminal()
        global _OBS_SUPPORT
        if probe_url:
            try:
                def _probe_obs():
                    with _urllib.urlopen(probe_url, timeout=5) as _r:
                        return _r.read()
                _OBS_SUPPORT = bool(await asyncio.to_thread(_probe_obs))
            except Exception as e:
                log.warning(f"[skill] 启动探测失败（走 skill_files 兜底）: {type(e).__name__}")
        log.info(f"OBS 直连能力探测: supports_obs_url={_OBS_SUPPORT}")
        engine_by_rid = _engine_by_rid_from_register(client, ids, installed, device)
        log.info(f"RuntimeAgent registered: {ids} -> {server}, engines={list(engine_by_rid.values())}, "
                 f"poll={poll}s heartbeat={heartbeat}s max_concurrent={max_concurrent}")
        _touch_liveness_heartbeat()
        await _recover_orphans(client, ids, phase="startup")
        async with _startup_liveness():
            await _run_registration_probe(installed)

            await _patrol_workspaces_startup()

        _worker_sweep_task = None
        try:
            from src.domains.runtime.engine.cleanup import sweep_loop
            _worker_sweep_task = asyncio.create_task(sweep_loop())
            log.info("Worker sweeper loop started")
        except Exception as e:
            log.warning(f"Worker sweeper loop start failed: {e}")

        try:
            from src.kernel.config import WORKSPACE_DIR as _ws_dir
            _sweep_orphans_bg(_ws_dir, "worker-startup")
        except Exception as _oe:
            log.warning(f"worker startup orphan sweep dispatch failed: {_oe}")

        try:
            await _run_loop(client, ids, poll, heartbeat, max_concurrent, engine_by_rid,
                            installed=installed, device_name=device)
        except CredentialRevokedError:
            _note_credential_invalid(client, device, installed,
                                     reason="credential revoked by server (run loop)")
            _retire_revoked_credential("credential revoked by server (run loop)")
            print("RUNTIME_TOKEN revoked by server, worker exiting. "
                  "Reinstall with a new credential to rejoin.", file=sys.stderr)
            log.error("credential revoked by server, worker exiting (code 42)")
            raise SystemExit(42)
        finally:
            if _worker_sweep_task and not _worker_sweep_task.done():
                _worker_sweep_task.cancel()
            await client.close()

    asyncio.run(_amain())


if __name__ == "__main__":
    _euid_is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if "--self-check" in sys.argv[1:]:
        _missing = []
        for _m in (
            "src.domains.runtime.public",
            "src.domains.mgmt.public",
            "src.domains.insight.public",
            "src.domains.runtime.engine.skill_materialize",
            "src.kernel.repo_key",
        ):
            try:
                __import__(_m)
            except Exception as _ie:
                _missing.append(f"{_m}: {type(_ie).__name__}: {_ie}")
        if _missing:
            print("self-check FAILED: worker task-path imports broken:", file=sys.stderr)
            for _line in _missing:
                print(f"  - {_line}", file=sys.stderr)
            raise SystemExit(_EXIT_PREFLIGHT_FAILED)
        try:
            from src.kernel.session_manager import db as _schema_db
            from src.domains.runtime.distributed_locks_schema import (
                REPAIR_HINT as _schema_hint, startup_selfcheck)
            startup_selfcheck(_schema_db)
        except Exception as _schema_e:
            print("self-check FAILED: branch guard runtime schema not ready:", file=sys.stderr)
            print(f"  - {_schema_e.__class__.__name__}: {_schema_e}", file=sys.stderr)
            try:
                print(f"  fix: {_schema_hint}", file=sys.stderr)
            except Exception:
                print("  fix: reinstall/upgrade the worker package and run "
                      "python -m src.domains.runtime.distributed_locks_schema --ensure "
                      "in the worker install root", file=sys.stderr)
            raise SystemExit(_EXIT_PREFLIGHT_FAILED)
        _ls_status = "unknown"
        _ls_ok = False
        _ls_recovery = "确认锁库路径及其父目录对运行用户可写、文件系统非只读挂载，或通过 DEVOPS_DB_PATH 指向可写卷；仍失败时重装/升级 worker 包"
        try:
            from src.domains.runtime.engine.dependency_check import (
                ensure_lock_store_health as _ensure_lock_store_health,
                format_lock_store_diagnostic as _fmt_ls_diag,
                LOCK_STORE_RECOVERY_HINT as _ls_recovery,
            )
            _ls_res = _ensure_lock_store_health(
                log_sink=lambda m: print(m, file=sys.stderr),
                attempt_repair=True)
            _ls_status = str(_ls_res.get("status") or "unknown")
            _ls_ok = bool(_ls_res.get("ok")) and _ls_status == "writable"
            if not _ls_ok:
                _ls_diag = _ls_res.get("diagnostic") or {}
                print(f"self-check WARNING lock-store status={_ls_status}: "
                      + _fmt_ls_diag(_ls_diag), file=sys.stderr)
                print(f"self-check WARNING lock-store recovery: {_ls_recovery}",
                      file=sys.stderr)
        except Exception as _ls_err:
            print(f"self-check WARNING lock-store probe failed: "
                  f"{type(_ls_err).__name__}: {_ls_err}", file=sys.stderr)
            print(f"self-check WARNING lock-store recovery: {_ls_recovery}",
                  file=sys.stderr)
        _selfcheck_head = ("self-check ok" if _ls_ok else "self-check warning")
        print(f"{_selfcheck_head}: platform={sys.platform} euid_guard={'root' if _euid_is_root else 'nonroot'} "
              f"task_path_imports=5 schema=ok lock_store={_ls_status}")
        raise SystemExit(0)
    if _euid_is_root and os.environ.get("GRAPE_ALLOW_ROOT_ENGINE") != "1":
        print("refusing to run the engine as root: workspace files would be root-owned and "
              "business writes (issue/<agent> dirs) would fail with EACCES. "
              "Run as the task owner (User=grape) or set GRAPE_ALLOW_ROOT_ENGINE=1.",
              file=sys.stderr)
        raise SystemExit(78)
    main()
