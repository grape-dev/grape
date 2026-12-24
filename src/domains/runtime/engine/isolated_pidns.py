"""隔离运行时 PID namespace 与 /proc 视图的一致性自检。

隔离进程由 ``build_bwrap_cmd`` 装配（``--unshare-all`` 建 PID namespace 后
``--proc /proc`` 挂载对应 procfs）。装配若漂移（漏 PID namespace、/proc 被宿主
bind 覆盖），进程内 ``getpid()`` 与 procfs 编号不同源，父进程按 PID 读
``/proc/<pid>/stat`` 找不到存活子进程，进程锁与重启判活用例会静默失真。

本模块在真实隔离装配里运行探针并核验：
- 自身 ``getpid()`` / ``/proc/self`` / ``/proc/<pid>/stat`` 编号一致；
- 父进程可读存活子进程的 ``/proc/<pid>/stat``；
- 进程锁竞争与按记录 PID 的重启判活用例可验证。

worker 启动时调用 ``startup_selfcheck``：不一致按模式 fail-fast（strict）或
写显式降级标记（degrade），不静默通过。
"""
from __future__ import annotations

import json
import logging
import os
import string
import subprocess
import sys
import tempfile

from src.kernel.startup_metrics import record_startup_degraded

logger = logging.getLogger("devops-bot")

SELFCHECK_MODE_ENV = "GRAPE_ISOLATED_PIDNS_SELFCHECK"
DEGRADED_ENV = "GRAPE_ISOLATED_PIDNS_DEGRADED"
DEGRADED_REASON_ENV = "GRAPE_ISOLATED_PIDNS_DEGRADED_REASON"
PROBE_TIMEOUT_ENV = "GRAPE_ISOLATED_PIDNS_PROBE_TIMEOUT"

MODE_STRICT = "strict"
MODE_DEGRADE = "degrade"
MODE_OFF = "off"

# Max steps when resolving the probe interpreter symlink chain (see
# _python_ro_paths): 16 covers the deepest observed chains; a visited set
# guards against symlink loops on top of this hard cap.
_SYMLINK_RESOLVE_MAX_STEPS = 16

REASON_BWRAP_UNAVAILABLE = "bwrap_unavailable"
REASON_PID_PROC_MISMATCH = "pid_proc_mismatch"
REASON_CHILD_STAT_INVISIBLE = "child_stat_invisible"
REASON_PROCESS_LOCK_FAILED = "process_lock_failed"
REASON_RESTART_FAILED = "restart_liveness_failed"
REASON_PROBE_FAILED = "probe_failed"

# Startup preflight exit code shared by the agent and cloud_worker entry
# points when the strict self-check blocks startup (named, not a literal).
# 79 与 78（sysexits.h EX_CONFIG，root 拒绝）及通用 1 区分；79 无标准定名，
# 来源在此登记（Issue #3490 预检约定），安装/升级脚本按该非零码中止并保留
# 旧 worker。各入口 import 此常量，不再各自落裸字面量。
EXIT_PREFLIGHT_FAILED = 79

__all__ = [
    "SELFCHECK_MODE_ENV",
    "DEGRADED_ENV",
    "DEGRADED_REASON_ENV",
    "MODE_STRICT",
    "MODE_DEGRADE",
    "MODE_OFF",
    "PidNsSelfCheckError",
    "EXIT_PREFLIGHT_FAILED",
    "run_startup_gate",
    "run_isolated_probe",
    "startup_selfcheck",
    "degradation_status",
]


class PidNsSelfCheckError(RuntimeError):
    """strict 模式探针不一致：worker 启动 fail-fast。"""

    def __init__(self, reason: str, result: dict | None = None):
        self.reason = reason
        self.result = result or {}
        detail = self.result.get("detail") or ""
        super().__init__(
            f"isolated pid namespace self-check failed: {reason}"
            + (f" ({detail})" if detail else ""))


# 探针时序常量：具名登记（不落裸字面量），依据见各注释。探针以 `python -c`
# 源码在隔离进程内执行、无法 import 本模块，故经 string.Template 注入下方
# _PROBE_SOURCE。
_PROBE_GONE_POLL_INTERVAL_S = 0.02
# 依据：/proc/<pid> 消失判定的轮询节奏；对象已被 SIGKILL，删除通常在毫秒级，
# 20ms 轮询既及时又不空转拖慢探针。
_PROBE_WAIT_GONE_TIMEOUT_S = 3.0
# 依据：SIGKILL 后 /proc 条目消失的宽松上界；超时即如实上报「未消失」，
# 不做二次猜测。
_PROBE_SETTLE_DELAY_S = 0.05
# 依据：子进程 spawn 到其 /proc 条目在父视图可读的稳定窗口；50ms 覆盖
# fork 完成与 procfs 条目落盘。
_PROBE_CHILD_LIVENESS_SLEEP_S = 2.0
# 依据：child_stat 可读性检查期间保持子进程存活的最短时长，远大于 settle 窗口。
_PROBE_DETACHED_LIVENESS_SLEEP_S = 5.0
# 依据：detached 进程需活过「记录 PID → reader 判活 → killpg」整段，5s 覆盖全部后续步骤。
_PROBE_FRESH_LIVENESS_SLEEP_S = 1.0
# 依据：fresh 进程仅需撑过一次 stat 读取（settle 窗口之后），1s 足够。
_PROBE_SUBPROC_TIMEOUT_S = 5
# 依据：locker/reader 均为秒级完成的一次性 `python -c` 脚本；5s 兜底防挂死。
_PROBE_REAP_TIMEOUT_S = 3
# 依据：SIGKILL 后 wait 收尸通常即时；3s 兜底防僵持阻塞探针收尾。

# bwrap 启动余量：镜像拉起/命名空间创建的开销上界（保守取值，非测量值）。
_BWRAP_STARTUP_MARGIN_S = 4.0

# 默认超时由上方具名时序常量推导的最坏路径上界，不再写死 15.0：
# 探针子进程超时两段(_PROBE_SUBPROC_TIMEOUT_S*2) + 僵尸回收(_PROBE_REAP_TIMEOUT_S)
# + /proc 消失等待(_PROBE_WAIT_GONE_TIMEOUT_S) + 稳定延迟两段
# (_PROBE_SETTLE_DELAY_S*2) + bwrap 启动余量(_BWRAP_STARTUP_MARGIN_S)，
# 合计 5*2+3+3.0+0.05*2+4.0 = 20.1s（覆盖 16.1s 的常量最坏路径合计并含 bwrap 启动）。
# 来源登记：保守上界而非测量值（<undecided: 待 p95/p99 探针时长分布测量收敛>）；
# 可用 GRAPE_ISOLATED_PIDNS_PROBE_TIMEOUT 覆盖。
_DEFAULT_TIMEOUT_S = (
    _PROBE_SUBPROC_TIMEOUT_S * 2
    + _PROBE_REAP_TIMEOUT_S
    + _PROBE_WAIT_GONE_TIMEOUT_S
    + _PROBE_SETTLE_DELAY_S * 2
    + _BWRAP_STARTUP_MARGIN_S
)

_PROBE_DETAIL_TAIL_CHARS = 400
# 依据：失败详情仅取 stderr 尾部作归因线索，限长保证日志/告警载荷有界。

# 探针在隔离进程内执行；只用标准库、只写自己的临时目录，
# 输出单行 JSON 供宿主解析。
_PROBE_SOURCE = string.Template(r'''
import fcntl, json, os, signal, subprocess, sys, tempfile, time

def stat_pid(pid):
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        return int(raw.split()[0])
    except (IndexError, ValueError):
        return None

def wait_gone(pid, timeout=${wait_gone_timeout_s}):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not os.path.exists("/proc/%d" % pid):
            return True
        time.sleep(${gone_poll_interval_s})
    return not os.path.exists("/proc/%d" % pid)

out = {}
work = tempfile.mkdtemp(prefix="grape-pidns-")
procs = []
try:
    pid = os.getpid()
    out["self_pid"] = pid
    try:
        out["proc_self_pid"] = int(open("/proc/self/stat").read().split()[0])
    except Exception:
        out["proc_self_pid"] = None
    try:
        out["proc_self_link_pid"] = int(os.readlink("/proc/self"))
    except Exception:
        out["proc_self_link_pid"] = None
    out["stat_self_pid"] = stat_pid(pid)

    # 存活子进程的 /proc/<pid>/stat 对父进程可见。
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(${child_liveness_sleep_s})"])
    procs.append(child.pid)
    time.sleep(${settle_delay_s})
    out["child_pid"] = child.pid
    out["child_stat_pid"] = stat_pid(child.pid)
    out["child_stat_visible"] = out["child_stat_pid"] == child.pid
    child.kill()
    child.wait()

    # 进程锁：父进程持有排他锁时，另一进程非阻塞抢锁必须失败。
    lock_path = os.path.join(work, "proc.lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    locker = (
        "import fcntl, sys\n"
        "fd = open(sys.argv[1], 'r+')\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    print('acquired')\n"
        "except BlockingIOError:\n"
        "    print('busy')\n"
    )
    try:
        r = subprocess.run([sys.executable, "-c", locker, lock_path],
                           capture_output=True, text=True, timeout=${subproc_timeout_s})
        out["process_lock_result"] = (r.stdout or "").strip()
        out["process_lock_conflict"] = out["process_lock_result"] == "busy"
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # 重启：脱离会话的子进程记 PID 到文件，新进程按记录 PID 判活；
    # 杀掉后旧 PID 不可见，新拉起的进程按新 PID 可见。
    pid_path = os.path.join(work, "stage.pid")
    detached = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(${detached_liveness_sleep_s})"],
                                start_new_session=True)
    procs.append(detached.pid)
    with open(pid_path, "w", encoding="utf-8") as fh:
        fh.write(str(detached.pid))
    reader = (
        "import json, sys\n"
        "pid = int(open(sys.argv[1]).read().strip())\n"
        "try:\n"
        "    raw = open('/proc/%d/stat' % pid).read().split()[0]\n"
        "    print(json.dumps({'pid': pid, 'stat_pid': int(raw)}))\n"
        "except Exception as e:\n"
        "    print(json.dumps({'pid': pid, 'stat_pid': None, 'error': str(e)}))\n"
    )
    rr = subprocess.run([sys.executable, "-c", reader, pid_path],
                        capture_output=True, text=True, timeout=${subproc_timeout_s})
    try:
        rec = json.loads((rr.stdout or "").strip() or "{}")
    except Exception:
        rec = {}
    out["restart_recorded_pid"] = detached.pid
    out["restart_reader_stat_pid"] = rec.get("stat_pid")
    out["restart_recorded_alive"] = rec.get("stat_pid") == detached.pid
    try:
        os.killpg(os.getpgid(detached.pid), signal.SIGKILL)
    except OSError:
        pass
    try:
        detached.wait(timeout=${reap_timeout_s})
    except Exception:
        pass
    out["restart_old_pid_gone"] = wait_gone(detached.pid)
    fresh = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(${fresh_liveness_sleep_s})"])
    procs.append(fresh.pid)
    time.sleep(${settle_delay_s})
    out["restart_fresh_pid"] = fresh.pid
    out["restart_fresh_stat_pid"] = stat_pid(fresh.pid)
    out["restart_fresh_visible"] = out["restart_fresh_stat_pid"] == fresh.pid
    fresh.kill()
    fresh.wait()
finally:
    for p in procs:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    try:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    except Exception:
        pass

out["pid_proc_consistent"] = (
    out.get("proc_self_pid") == out.get("self_pid")
    and out.get("proc_self_link_pid") == out.get("self_pid")
    and out.get("stat_self_pid") == out.get("self_pid"))
print(json.dumps(out))
''').substitute(
    gone_poll_interval_s=_PROBE_GONE_POLL_INTERVAL_S,
    wait_gone_timeout_s=_PROBE_WAIT_GONE_TIMEOUT_S,
    settle_delay_s=_PROBE_SETTLE_DELAY_S,
    child_liveness_sleep_s=_PROBE_CHILD_LIVENESS_SLEEP_S,
    detached_liveness_sleep_s=_PROBE_DETACHED_LIVENESS_SLEEP_S,
    fresh_liveness_sleep_s=_PROBE_FRESH_LIVENESS_SLEEP_S,
    subproc_timeout_s=_PROBE_SUBPROC_TIMEOUT_S,
    reap_timeout_s=_PROBE_REAP_TIMEOUT_S,
)


def _python_ro_paths() -> tuple[str, ...]:
    """探针解释器解析链上每一层目录（bwrap 内可执行被挂载的系统外 Python）。

    venv 的 `bin/python` 常是多层 symlink（bin/python → cpython-3.12…/bin/python3.12，
    其目录本身又是 uv 管理的 symlink 指向真实安装树）。只绑 realpath 终点目录时，
    bwrap 内 execvp 解析链走不到终点（中间 symlink 段未挂载 → ENOENT），自检恒 degrade。
    故对解析链逐段收集 dirname。
    """
    candidates = [
        sys.prefix,
        sys.base_prefix,
    ]
    # Named guard for the symlink resolution chain: 16 covers the deepest
    # observed chains (venv bin/python -> cpython -> uv-managed install tree);
    # `visited` additionally detects cycles so a symlink loop cannot silently
    # burn the whole budget (QA CS2-01).
    resolved = sys.executable
    visited: set[str] = set()
    for _ in range(_SYMLINK_RESOLVE_MAX_STEPS):
        if resolved in visited:
            break
        visited.add(resolved)
        candidates.append(os.path.dirname(resolved))
        parent = os.path.dirname(resolved)
        try:
            target = os.readlink(resolved)
        except OSError:
            break
        resolved = target if os.path.isabs(target) else os.path.normpath(
            os.path.join(parent, target))
    candidates.append(os.path.dirname(os.path.realpath(sys.executable)))
    seen: list[str] = []
    for path in candidates:
        if path and path not in seen and os.path.isdir(path):
            seen.append(path)
    return tuple(seen)


def _probe_timeout(timeout: float | None) -> float:
    if timeout is not None:
        try:
            value = float(timeout)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    raw = (os.environ.get(PROBE_TIMEOUT_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_TIMEOUT_S


def _judge_probe(data: dict) -> tuple[bool, str]:
    if not data.get("pid_proc_consistent"):
        return False, REASON_PID_PROC_MISMATCH
    if not data.get("child_stat_visible"):
        return False, REASON_CHILD_STAT_INVISIBLE
    if not data.get("process_lock_conflict"):
        return False, REASON_PROCESS_LOCK_FAILED
    restart_ok = (
        data.get("restart_recorded_alive") is True
        and data.get("restart_old_pid_gone") is True
        and data.get("restart_fresh_visible") is True
    )
    if not restart_ok:
        return False, REASON_RESTART_FAILED
    return True, ""


def run_isolated_probe(*, timeout: float | None = None) -> dict:
    """在真实隔离装配里运行一致性探针，返回结构化结果。"""
    from src.domains.runtime.agents.sandbox._compat_module import build_bwrap_cmd

    workdir = ""
    try:
        workdir = tempfile.mkdtemp(prefix="grape-isolated-probe-")
        wrap = build_bwrap_cmd(
            workdir, "", force=True, extra_ro_paths=_python_ro_paths())
        if not wrap:
            return {
                "ok": False,
                "reason": REASON_BWRAP_UNAVAILABLE,
                "detail": "bwrap isolation assembly unavailable",
                "result": {},
                "isolated": False,
            }
        cmd = wrap + [sys.executable, "-c", _PROBE_SOURCE]
        # venv 解释器是多层 symlink：pyvenv.cfg 的 home 指向中间 symlink 段，该段
        # 在沙箱内不可整体 bind（bwrap 对 symlink 目录 bind 报 ENOENT），Python 会
        # 回退到编译期前缀 /install 找不到 stdlib。显式 PYTHONHOME 指向已 ro-bind
        # 的 base_prefix 真实树，stdlib 解析不经过 symlink 段。
        probe_env = dict(os.environ)
        probe_env["PYTHONHOME"] = sys.base_prefix
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_probe_timeout(timeout), env=probe_env)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        data: dict = {}
        if lines:
            try:
                data = json.loads(lines[-1])
            except json.JSONDecodeError:
                data = {}
        if not isinstance(data, dict) or not data:
            detail = (proc.stderr or "").strip()[-_PROBE_DETAIL_TAIL_CHARS:]
            return {
                "ok": False,
                "reason": REASON_PROBE_FAILED,
                "detail": detail or f"probe exit={proc.returncode}, no json output",
                "result": {},
                "isolated": True,
            }
        ok, reason = _judge_probe(data)
        detail = ""
        if not ok:
            detail = (
                f"self_pid={data.get('self_pid')} "
                f"proc_self_pid={data.get('proc_self_pid')} "
                f"stat_self_pid={data.get('stat_self_pid')} "
                f"child_stat_visible={data.get('child_stat_visible')} "
                f"process_lock_conflict={data.get('process_lock_conflict')} "
                f"restart_recorded_alive={data.get('restart_recorded_alive')} "
                f"restart_old_pid_gone={data.get('restart_old_pid_gone')} "
                f"restart_fresh_visible={data.get('restart_fresh_visible')}")
        return {
            "ok": ok,
            "reason": reason,
            "detail": detail,
            "result": data,
            "isolated": True,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "reason": REASON_PROBE_FAILED,
            "detail": f"probe timed out after {exc.timeout}s",
            "result": {},
            "isolated": True,
        }
    except Exception as exc:
        return {
            "ok": False,
            "reason": REASON_PROBE_FAILED,
            "detail": f"{type(exc).__name__}: {exc}",
            "result": {},
            "isolated": False,
        }
    finally:
        if workdir:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)


def degradation_status() -> dict:
    """当前进程是否处于隔离 PID/proc 能力降级标记。"""
    flag = (os.environ.get(DEGRADED_ENV) or "").strip()
    return {
        "degraded": flag in ("1", "true", "yes"),
        "reason": (os.environ.get(DEGRADED_REASON_ENV) or "").strip(),
    }


def _resolve_mode(mode: str | None) -> str:
    raw = (mode if mode is not None else os.environ.get(SELFCHECK_MODE_ENV, ""))
    value = str(raw or "").strip().lower()
    if value in (MODE_STRICT, MODE_DEGRADE, MODE_OFF):
        return value
    return MODE_DEGRADE


def startup_selfcheck(*, mode: str | None = None, timeout: float | None = None,
                      log_sink=None) -> dict:
    """worker 启动自检：ok / degraded / fail-fast。

    strict：探针不一致（含隔离装配不可用）抛 PidNsSelfCheckError 阻断启动。
    degrade（默认）：显式写降级标记与告警，继续启动，不静默通过。
    off：显式关闭自检，清掉旧降级标记。
    """
    resolved = _resolve_mode(mode)
    say = log_sink or (lambda msg: logger.warning(msg))

    if resolved == MODE_OFF:
        os.environ.pop(DEGRADED_ENV, None)
        os.environ.pop(DEGRADED_REASON_ENV, None)
        say("[ISOLATED_PIDNS_SELFCHECK] disabled by mode=off")
        return {"status": "disabled", "ok": None, "mode": resolved,
                "reason": "", "detail": "", "result": {}}

    probe = run_isolated_probe(timeout=timeout)
    if probe.get("ok"):
        os.environ.pop(DEGRADED_ENV, None)
        os.environ.pop(DEGRADED_REASON_ENV, None)
        result = probe.get("result") or {}
        say(f"[ISOLATED_PIDNS_SELFCHECK] ok self_pid={result.get('self_pid')} "
            f"child_pid={result.get('child_pid')}")
        return {"status": "ok", "ok": True, "mode": resolved,
                "reason": "", "detail": "", "result": result}

    reason = probe.get("reason") or REASON_PROBE_FAILED
    detail = probe.get("detail") or ""
    if resolved == MODE_STRICT:
        say(f"[ISOLATED_PIDNS_SELFCHECK] fail-fast reason={reason} detail={detail}")
        raise PidNsSelfCheckError(reason, probe)

    os.environ[DEGRADED_ENV] = "1"
    os.environ[DEGRADED_REASON_ENV] = reason
    # Surface the degradation through the startup metrics counter as well
    # (not only the WARNING log + env markers), matching card_sources.py /
    # skill_sync.py. No-op when the metrics collector is not installed
    # (worker package without prometheus_client).
    record_startup_degraded("isolated_pidns", reason)
    say(f"[ISOLATED_PIDNS_DEGRADED] isolated pid namespace capability degraded: "
        f"reason={reason} detail={detail}")
    return {"status": "degraded", "ok": False, "mode": resolved,
            "reason": reason, "detail": detail,
            "result": probe.get("result") or {}}


def run_startup_gate(log, *, exit_code=EXIT_PREFLIGHT_FAILED) -> dict:
    """Shared startup gate for the agent and cloud_worker entry points.

    Runs the isolated-pidns startup self-check once and routes the outcome:
    strict-mode failures (``PidNsSelfCheckError``) exit with ``exit_code``;
    degrade-mode failures carry the explicit degradation marker written by
    ``startup_selfcheck`` itself.

    Unexpected exceptions are deliberately NOT caught here: swallowing them
    into a bare warning would start the process without either a fail-fast
    exit or an explicit degradation marker. Genuine probe outcomes are already
    classified (ok / degraded / fail-fast) by ``startup_selfcheck``; anything
    else must propagate so startup fails loudly instead of running in an
    undeclared state.
    """
    try:
        status = startup_selfcheck(log_sink=lambda m: log.warning(m))
    except PidNsSelfCheckError as exc:
        log.error(f"isolated pidns self-check blocked startup: {exc}")
        raise SystemExit(exit_code)
    if status.get("status") == "ok":
        result = status.get("result") or {}
        log.info(f"isolated pidns self-check ok: self_pid={result.get('self_pid')}")
    return status
