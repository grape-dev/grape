"""stage 子进程的生命周期判定与收敛。

``step/{stage}/run`` 启动 ``run_analysis`` 子进程后，状态落在该 stage 目录的
``run.json``。本模块把「脱离启动 / pid 判活 / 复用或重发 / 终态收敛 / 轮询载荷」
收敛到一处口径，由运行时在启动点与 ``step/run`` 入口复用；路由与任务目录约定
仍归运行时仓库（见 ``docs/issue-4833/integration.md``）。

判活依赖 ``run.json`` 的 ``pid`` / ``pgid`` / ``cmdline``：pid 可能被系统复用，
所以存活必须通过进程组校验，``/proc/<pid>/cmdline`` 可读时再校验前缀；无 ``/proc``
或 cmdline 暂空（fork/exec 窗口）时保留进程组口径，宁可复用也不重复拉起。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from .run_stage_meta import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCESS,
    atomic_write_json,
    file_lock,
    is_terminal_status,
    norm_status,
    now_iso,
    read_json,
)

log = logging.getLogger("devops-bot")

__all__ = [
    "RUN_STATE_FILE",
    "STAGE_META_FILE",
    "FIELD_STATUS",
    "FIELD_STATE",
    "FIELD_PID",
    "FIELD_PGID",
    "FIELD_STARTED_AT",
    "FIELD_CMDLINE",
    "FIELD_REDISPATCH_COUNT",
    "FIELD_EXIT_CODE",
    "FIELD_FINISHED_AT",
    "FIELD_ERROR",
    "STATUS_RUNNING",
    "STATUS_SUCCESS",
    "STATUS_FAILED",
    "ACTION_TERMINAL",
    "ACTION_REUSE",
    "ACTION_DISPATCH",
    "ACTION_FAIL",
    "StageProcessError",
    "StagePathNotAllowed",
    "StageProcessSpawnError",
    "SpawnedProcess",
    "is_pid_alive",
    "read_proc_cmdline",
    "verify_process_identity",
    "inspect_stage_process",
    "plan_stage_dispatch",
    "read_stage_state",
    "stage_paths",
    "record_process_start",
    "spawn_detached",
    "finish_stage_process",
    "converge_dead_process",
    "dispatch_stage_process",
    "poll_payload",
    "StageProcessFile",
]

RUN_STATE_FILE = "run.json"
STAGE_META_FILE = "meta.json"

FIELD_STATUS = "status"
FIELD_STATE = "state"
FIELD_PID = "pid"
FIELD_PGID = "pgid"
FIELD_STARTED_AT = "started_at"
FIELD_CMDLINE = "cmdline"
FIELD_REDISPATCH_COUNT = "redispatch_count"
FIELD_EXIT_CODE = "exit_code"
FIELD_FINISHED_AT = "finished_at"
FIELD_ERROR = "error"

ACTION_TERMINAL = "terminal"
ACTION_REUSE = "reuse"
ACTION_DISPATCH = "dispatch"
ACTION_FAIL = "fail"

_STAGE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\u4e00-\u9fff-]*")
_PROC_UNAVAILABLE = not os.path.isdir("/proc")
_ZOMBIE_STATES = frozenset({"Z", "X"})


class StageProcessError(Exception):

    code = "stage_process_error"


class StagePathNotAllowed(StageProcessError):

    code = "stage_path_not_allowed"


class StageProcessSpawnError(StageProcessError):

    code = "stage_spawn_failed"


@dataclass
class SpawnedProcess:
    pid: int
    pgid: int
    cmdline_marker: str
    process: object = None


def _int_or_zero(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _is_success_exit(exit_code) -> bool:
    if exit_code is None:
        return False
    try:
        return int(exit_code) == 0
    except (TypeError, ValueError):
        return False


def _norm_stage(stage) -> str:
    name = str(stage or "").strip()
    if not name or not _STAGE_RE.fullmatch(name):
        raise StagePathNotAllowed(f"非法 stage 名: {stage!r}")
    return name


def _norm_state(state) -> dict:
    return dict(state) if isinstance(state, Mapping) else {}


# ── 路径 ──────────────────────────────────────────────────────────────────

def stage_paths(run_dir, stage) -> dict:
    raw = str(run_dir or "").strip()
    if not raw:
        raise StagePathNotAllowed("run_dir 为空")
    name = _norm_stage(stage)
    stage_dir = os.path.join(os.path.abspath(raw), name)
    return {
        "stage_dir": stage_dir,
        "state_path": os.path.join(stage_dir, RUN_STATE_FILE),
        "meta_path": os.path.join(stage_dir, STAGE_META_FILE),
    }


def read_stage_state(state_path) -> dict:
    return _norm_state(read_json(str(state_path)))


# ── 判活 ──────────────────────────────────────────────────────────────────

def is_pid_alive(pid) -> bool:
    target = _int_or_zero(pid)
    if not target:
        return False
    try:
        os.kill(target, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    # 已退出但尚未被回收的子进程（Z/X）仍能通过 kill(0) 探测，按已死处理。
    return _read_proc_state(target) not in _ZOMBIE_STATES


def read_proc_cmdline(pid) -> list[str]:
    target = _int_or_zero(pid)
    if not target:
        return []
    try:
        with open(f"/proc/{target}/cmdline", "rb") as handle:
            raw = handle.read()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


def _read_proc_state(pid) -> str:
    target = _int_or_zero(pid)
    if not target:
        return ""
    try:
        with open(f"/proc/{target}/stat", "r", encoding="utf-8") as handle:
            raw = handle.read()
    except OSError:
        return ""
    # /proc/<pid>/stat: pid (comm) state ...；comm 可含空格与括号。
    tail = raw.rsplit(")", 1)[-1].strip()
    return tail[:1]


def verify_process_identity(pid, *, pgid=0, cmdline_marker="") -> dict:
    target = _int_or_zero(pid)
    marker = str(cmdline_marker or "").strip()
    alive = is_pid_alive(target)
    cmdline = read_proc_cmdline(target) if alive else []
    proc_state = _read_proc_state(target) if alive else ""
    running = alive and proc_state not in _ZOMBIE_STATES

    expected_pgid = _int_or_zero(pgid)
    pgid_ok = True
    if expected_pgid and running:
        try:
            pgid_ok = os.getpgid(target) == expected_pgid
        except ProcessLookupError:
            pgid_ok = False
        except PermissionError:
            pgid_ok = True
        except OSError:
            pgid_ok = False

    cmdline_ok = True
    if marker and running and not _PROC_UNAVAILABLE:
        joined = " ".join(cmdline)
        # fork/exec 窗口内 cmdline 可能短暂为空：无法核验身份时按存活复用，
        # 否则 step/run 会在子进程刚拉起时误判 stale 并重复拉起。
        cmdline_ok = not joined or marker in joined

    return {
        "alive": alive,
        "running": running,
        "identity_ok": bool(running and pgid_ok and cmdline_ok),
        "pgid": expected_pgid,
        "cmdline": " ".join(cmdline),
        "proc_available": not _PROC_UNAVAILABLE,
    }


def inspect_stage_process(state) -> dict:
    current = _norm_state(state)
    status = norm_status(current.get(FIELD_STATUS) or current.get(FIELD_STATE) or "")
    pid = _int_or_zero(current.get(FIELD_PID))
    pgid = _int_or_zero(current.get(FIELD_PGID))
    ident = verify_process_identity(
        pid, pgid=pgid, cmdline_marker=current.get(FIELD_CMDLINE) or "")

    if is_terminal_status(status):
        phase = "terminal"
    elif not pid:
        phase = "legacy"
    elif ident["identity_ok"]:
        phase = "alive"
    elif ident["alive"]:
        phase = "stale"
    else:
        phase = "dead"

    return {
        "status": status,
        "terminal": is_terminal_status(status),
        "pid": pid,
        "pgid": pgid,
        "legacy": not pid,
        "phase": phase,
        "alive": ident["alive"],
        "identity_ok": ident["identity_ok"],
        "cmdline": ident["cmdline"],
        "redispatch_count": _int_or_zero(current.get(FIELD_REDISPATCH_COUNT)),
    }


def plan_stage_dispatch(state, *, max_redispatch=1) -> dict:
    info = inspect_stage_process(state)
    limit = _int_or_zero(max_redispatch)
    if info["terminal"]:
        action, redispatch = ACTION_TERMINAL, False
    elif info["phase"] == "alive":
        action, redispatch = ACTION_REUSE, False
    else:
        had_run = info["pid"] > 0 or info["status"] == STATUS_RUNNING
        if had_run and info["redispatch_count"] >= limit:
            action, redispatch = ACTION_FAIL, False
        else:
            action, redispatch = ACTION_DISPATCH, had_run
    return {"action": action, "redispatch": redispatch, **info}


# ── 启动 ──────────────────────────────────────────────────────────────────

def _open_redirect(path):
    if not path:
        return subprocess.DEVNULL
    target = os.path.abspath(str(path))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    return open(target, "ab")


def _default_marker(argv: list[str]) -> str:
    return os.path.basename(argv[0]) if argv else ""


_REAP_MARKER = "_stage_process_reaping"


def _reap_async(process) -> bool:
    """后台等待子进程退出，回收其内核进程表项，避免留下僵尸。"""
    if process is None or not callable(getattr(process, "wait", None)):
        return False
    try:
        if getattr(process, _REAP_MARKER, False):
            return False
        setattr(process, _REAP_MARKER, True)
    except (AttributeError, TypeError):
        return False

    def _wait():
        try:
            process.wait()
        except Exception as exc:  # noqa: BLE001 - 回收失败只记录，不影响派发结果
            log.debug("run_stage_process: reap failed: %s", exc)

    threading.Thread(
        target=_wait, name="stage-process-reaper", daemon=True).start()
    return True


def spawn_detached(argv, *, cwd=None, stdout_path=None, stderr_path=None,
                   env=None, cmdline_marker="") -> SpawnedProcess:
    command = [str(part) for part in (argv or [])]
    if not command or not command[0]:
        raise StageProcessSpawnError("spawn 需要非空 argv")

    # 子进程不得继承密钥环本地运维权限标记（否则单进程父进程派生的 stage
    # 子进程会同时满足 caller_domain()==None + 标记，绕过写/DDL 门禁）。
    from src.kernel.security_audit import strip_keyring_local_admin_env
    child_env = strip_keyring_local_admin_env(env)

    stdout = _open_redirect(stdout_path)
    stderr = _open_redirect(stderr_path)
    try:
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(cwd) if cwd else None,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                close_fds=True,
                env=child_env,
            )
        except Exception as exc:  # noqa: BLE001 - 统一收敛为可判定启动失败
            raise StageProcessSpawnError(f"spawn 失败: {exc}") from exc
    finally:
        for handle in (stdout, stderr):
            if handle is not None and handle is not subprocess.DEVNULL:
                try:
                    handle.close()
                except OSError:
                    pass

    pgid = _group_of(proc.pid) or proc.pid
    marker = str(cmdline_marker or "").strip() or _default_marker(command)
    _reap_async(proc)
    return SpawnedProcess(
        pid=proc.pid, pgid=pgid, cmdline_marker=marker, process=proc)


# ── 状态写回 ──────────────────────────────────────────────────────────────

def _record_start_locked(state, *, pid, pgid=None, cmdline_marker="",
                         redispatch=False, now=None, extra=None) -> dict:
    target_pid = _int_or_zero(pid)
    if not target_pid:
        raise ValueError("record_process_start 需要有效 pid")

    current = _norm_state(state)
    group = _int_or_zero(pgid) or _group_of(target_pid)

    stamp = now_iso(now)
    previous_count = _int_or_zero(current.get(FIELD_REDISPATCH_COUNT))
    current[FIELD_STATUS] = STATUS_RUNNING
    current[FIELD_STATE] = STATUS_RUNNING
    current[FIELD_PID] = target_pid
    current[FIELD_PGID] = group
    current[FIELD_STARTED_AT] = stamp
    current[FIELD_CMDLINE] = str(cmdline_marker or "").strip()
    current[FIELD_REDISPATCH_COUNT] = (
        previous_count + 1 if redispatch else 0)
    for stale_field in (FIELD_EXIT_CODE, FIELD_FINISHED_AT, FIELD_ERROR):
        current.pop(stale_field, None)
    if isinstance(extra, Mapping) and extra:
        current.update(extra)
    return current


def record_process_start(state_path, *, pid, pgid=None, cmdline_marker="",
                         redispatch=False, now=None, extra=None) -> dict:
    path = str(state_path)
    with file_lock(path):
        state = _record_start_locked(
            read_json(path), pid=pid, pgid=pgid,
            cmdline_marker=cmdline_marker, redispatch=redispatch,
            now=now, extra=extra)
        atomic_write_json(path, state)
        return state


def _finish_locked(state, *, status=None, exit_code=None, output_hash=None,
                   error="", now=None, extra=None) -> dict:
    current = _norm_state(state)
    if status is None:
        raw_status = STATUS_SUCCESS if _is_success_exit(exit_code) else STATUS_FAILED
    else:
        raw_status = str(status).strip().lower()
    if not is_terminal_status(raw_status):
        raise ValueError(
            f"finish_stage_process 只接受终态, got: {status!r}")

    message = str(error or "").strip()
    current[FIELD_STATUS] = raw_status
    current[FIELD_STATE] = raw_status
    current[FIELD_FINISHED_AT] = now_iso(now)
    if exit_code is not None:
        current[FIELD_EXIT_CODE] = exit_code
    if output_hash is not None:
        current["output_hash"] = str(output_hash or "")
    if message:
        current[FIELD_ERROR] = message
    else:
        current.pop(FIELD_ERROR, None)
    if isinstance(extra, Mapping) and extra:
        current.update(extra)
    return current


def finish_stage_process(state_path, *, status=None, exit_code=None,
                         output_hash=None, flush=None, error="", now=None,
                         extra=None) -> dict:
    path = str(state_path)
    failure = str(error or "").strip()
    if callable(flush):
        try:
            flush()
        except Exception as exc:  # noqa: BLE001 - 落盘失败必须收敛为终态
            failure = f"flush failed: {exc}"
            status = STATUS_FAILED
    with file_lock(path):
        state = _finish_locked(
            read_json(path), status=status, exit_code=exit_code,
            output_hash=output_hash, error=failure, now=now, extra=extra)
        atomic_write_json(path, state)
        return state


# ── 派发编排 ──────────────────────────────────────────────────────────────

def _group_of(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except OSError:
        return 0


def _argv_of(value) -> list[str]:
    args = getattr(value, "args", None)
    if isinstance(args, str):
        return [args]
    return [str(part) for part in (args or [])]


def _coerce_spawned(value) -> SpawnedProcess:
    if isinstance(value, SpawnedProcess):
        _reap_async(value.process)
        return value
    pid = _int_or_zero(getattr(value, "pid", 0))
    if pid:
        _reap_async(value)
        return SpawnedProcess(
            pid=pid, pgid=_group_of(pid),
            cmdline_marker=_default_marker(_argv_of(value)), process=value)
    if isinstance(value, Mapping) and _int_or_zero(value.get("pid")):
        pid = _int_or_zero(value.get("pid"))
        return SpawnedProcess(
            pid=pid,
            pgid=_int_or_zero(value.get("pgid")) or _group_of(pid),
            cmdline_marker=str(value.get("cmdline_marker") or ""),
            process=value)
    raise TypeError(f"spawn 返回值无法识别: {type(value).__name__}")


def _dead_message(state) -> str:
    info = inspect_stage_process(state)
    pid = info["pid"]
    if pid and info["alive"]:
        return (f"stage process pid={pid} no longer matches recorded identity; "
                f"terminal state missing")
    if pid:
        return (f"stage process pid={pid} not alive; terminal state missing "
                f"after one redispatch")
    return "stage process has no recorded pid and no terminal state; redispatch limit reached"


def converge_dead_process(state_path, *, flush=None, now=None, error="") -> dict:
    """把已死且无终态的 stage 收敛为 failed；存活/终态/未启动不动。"""
    path = str(state_path)
    state = _norm_state(read_json(path))
    info = inspect_stage_process(state)
    if info["terminal"]:
        return {"converged": False, "reason": "terminal", "state": state}
    if info["phase"] == "alive":
        return {"converged": False, "reason": "alive", "state": state}
    if info["phase"] == "legacy" and info["status"] != STATUS_RUNNING:
        return {"converged": False, "reason": "not_started", "state": state}

    failure = str(error or "").strip()
    if callable(flush):
        try:
            flush()
        except Exception as exc:  # noqa: BLE001 - 落盘失败同样收敛为终态
            failure = f"flush failed: {exc}"

    with file_lock(path):
        current = _norm_state(read_json(path))
        current_info = inspect_stage_process(current)
        if current_info["terminal"]:
            return {"converged": False, "reason": "terminal", "state": current}
        if current_info["phase"] == "alive":
            return {"converged": False, "reason": "relaunched", "state": current}
        final = _finish_locked(
            current, status=STATUS_FAILED,
            error=failure or _dead_message(current), now=now)
        atomic_write_json(path, final)
        return {"converged": True, "reason": "dead", "state": final}


def dispatch_stage_process(state_path, spawn, *, max_redispatch=1,
                           now=None) -> dict:
    if not callable(spawn):
        raise TypeError("spawn 必须是可调用对象")
    path = str(state_path)
    with file_lock(path):
        state = _norm_state(read_json(path))
        decision = plan_stage_dispatch(state, max_redispatch=max_redispatch)
        action = decision["action"]

        if action in (ACTION_TERMINAL, ACTION_REUSE):
            return {"action": action, "spawned": False,
                    "state": state, "decision": decision}

        if action == ACTION_FAIL:
            final = _finish_locked(
                state, status=STATUS_FAILED, error=_dead_message(state), now=now)
            atomic_write_json(path, final)
            return {"action": action, "spawned": False,
                    "state": final, "decision": decision}

        spawned = _coerce_spawned(spawn())
        final = _record_start_locked(
            state, pid=spawned.pid, pgid=spawned.pgid,
            cmdline_marker=spawned.cmdline_marker,
            redispatch=decision["redispatch"], now=now)
        atomic_write_json(path, final)
        return {"action": action, "spawned": True, "state": final,
                "decision": decision, "pid": spawned.pid,
                "pgid": spawned.pgid}


# ── 轮询载荷 ──────────────────────────────────────────────────────────────

def poll_payload(state_path, *, meta_path=None) -> dict:
    path = os.path.abspath(str(state_path))
    info = inspect_stage_process(read_stage_state(path))
    target_meta = str(meta_path or "").strip() or os.path.join(
        os.path.dirname(path), STAGE_META_FILE)
    return {
        "status": info["status"],
        "state": info["status"],
        "terminal": info["terminal"],
        "pid": info["pid"],
        "pgid": info["pgid"],
        "alive": info["alive"],
        "identity_ok": info["identity_ok"],
        "phase": info["phase"],
        "state_path": path,
        "meta_path": os.path.abspath(target_meta),
    }


class StageProcessFile:
    """单个 stage 的 ``run.json`` 文件级门面；锁内读-改-原子写。"""

    def __init__(self, state_path, meta_path=None):
        path = str(state_path or "").strip()
        if not path:
            raise ValueError("StageProcessFile 需要非空 state_path")
        self.state_path = os.path.abspath(path)
        self.meta_path = os.path.abspath(str(meta_path)) if meta_path else \
            os.path.join(os.path.dirname(self.state_path), STAGE_META_FILE)

    def read(self) -> dict:
        return read_stage_state(self.state_path)

    def record_start(self, *, pid, pgid=None, cmdline_marker="",
                     redispatch=False, now=None, extra=None) -> dict:
        return record_process_start(
            self.state_path, pid=pid, pgid=pgid,
            cmdline_marker=cmdline_marker, redispatch=redispatch,
            now=now, extra=extra)

    def inspect(self) -> dict:
        return inspect_stage_process(self.read())

    def plan(self, *, max_redispatch=1) -> dict:
        return plan_stage_dispatch(self.read(), max_redispatch=max_redispatch)

    def finish(self, *, status=None, exit_code=None, output_hash=None,
               flush=None, error="", now=None, extra=None) -> dict:
        return finish_stage_process(
            self.state_path, status=status, exit_code=exit_code,
            output_hash=output_hash, flush=flush, error=error,
            now=now, extra=extra)

    def converge(self, *, flush=None, now=None, error="") -> dict:
        return converge_dead_process(
            self.state_path, flush=flush, now=now, error=error)

    def dispatch(self, spawn, *, max_redispatch=1, now=None) -> dict:
        return dispatch_stage_process(
            self.state_path, spawn, max_redispatch=max_redispatch, now=now)

    def payload(self) -> dict:
        return poll_payload(self.state_path, meta_path=self.meta_path)