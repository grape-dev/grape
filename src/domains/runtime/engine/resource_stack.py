"""Per-task resource lifecycle manager (Cordis effect/dispose pattern adapted for Grape).

All temporary resources (overlay dirs, tmp files, tracked procs) register here.
On task completion (success/failure/exception), call dispose() to release
everything in LIFO order - guaranteed cleanup on any path.
"""
import contextlib
import glob
import logging
import os
import shutil
import signal
import time

log = logging.getLogger("devops-bot")

# Issue #5054：长命令尾部回显默认行数（可经 HWCLOUD_OUTPUT_TAIL_LINES 覆盖）。
DEFAULT_OUTPUT_TAIL_LINES = 20
_TAIL_CHUNK = 8192
_TAIL_MAX_BYTES = 1024 * 1024


def tail_lines(path: str, lines: int = DEFAULT_OUTPUT_TAIL_LINES) -> str:
    """读取文件尾部 N 行（从文件末尾分块回读，不整文件载入）。

    长命令（pip/pytest/git push）日志可达数十 MB；整文件 readlines 会放大内存，
    这里从末尾按 8KB 块回读，最多回溯 1MB，取到足够行数即停。
    文件不存在/不可读/空文件返回空串（降级，不抛异常）。
    """
    try:
        n = int(lines)
    except Exception:
        n = DEFAULT_OUTPUT_TAIL_LINES
    if n <= 0 or not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return ""
            pos = size
            buf = b""
            while pos > 0 and buf.count(b"\n") <= n and (size - pos) < _TAIL_MAX_BYTES:
                step = min(_TAIL_CHUNK, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
            text = buf.decode("utf-8", errors="replace")
    except Exception:
        return ""
    rows = text.splitlines()
    if pos > 0 and rows:
        # 首行可能被块边界截断，丢弃
        rows = rows[1:]
    if len(rows) > n:
        rows = rows[-n:]
    return "\n".join(rows)


def _read_exit_code(path: str):
    """读取 exit.code 文件为 int；缺失/非数字返回 None（进程可能仍在运行）。"""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read().strip()
    except Exception:
        return None
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        # 非数字（进程仍在写/内容异常）按 docstring 契约返回 None，
        # 不让原始字符串流入 done.process_results.exit_code。
        log.debug(f"exit.code not numeric: {raw!r} ({path})")
        return None


def exit_code_ready(exit_code_path: str) -> bool:
    """exit.code 是否已可解析（后台化进程完成的可靠哨兵）。"""
    return bool(exit_code_path) and _read_exit_code(exit_code_path) is not None


def wait_for_exit_code(exit_code_path: str, timeout: float = 0.0,
                       poll_interval: float = 0.1) -> bool:
    """Issue #5300：阻塞等待 exit.code 落盘可读，避免读到空输出/半截输出。

    后台化命令的 `stdout.log` / `stderr.log` / `exit.code` 由子进程结束后写入；
    完成前读取只能拿到空文件。这里以 `exit.code` 可解析作为完成哨兵轮询等待，
    超时返回 False（不抛异常，调用方降级为「结果未知」）。
    """
    if not exit_code_path:
        return False
    if _read_exit_code(exit_code_path) is not None:
        return True
    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        interval = max(0.01, float(poll_interval or 0.1))
    except (TypeError, ValueError):
        return False
    while time.monotonic() < deadline:
        time.sleep(interval)
        if _read_exit_code(exit_code_path) is not None:
            return True
    return _read_exit_code(exit_code_path) is not None


# Issue #5300：exit.code 落盘后输出文件仍可能被后续 flush 追加（openagent-go
# 不保证 exit.code 一定最后写）。回读前要求 stdout/stderr 大小连续稳定
# `_OUTPUT_SETTLE_SECONDS` 才认定写入完成，规避「exit.code 先写、输出后写」
# 导致的原缺陷复现。注意：exit.code 已就绪但输出仍为空时，空文件的大小稳定
# 不能作为完成证据（可能是 flush 延迟），须继续等到出现内容或预算耗尽。
_OUTPUT_SETTLE_SECONDS = 0.3
_OUTPUT_SETTLE_TIMEOUT = 2.0


def _output_size(stdout_path: str, stderr_path: str) -> int:
    total = 0
    for path in (stdout_path, stderr_path):
        if not path:
            continue
        try:
            total += os.path.getsize(path)
        except OSError as e:
            log.debug(f"resource_stack: output size probe skipped {path}: {e}")
    return total


def wait_for_output_settle(stdout_path: str = "", stderr_path: str = "",
                           settle_seconds: float = _OUTPUT_SETTLE_SECONDS,
                           timeout: float = _OUTPUT_SETTLE_TIMEOUT,
                           poll_interval: float = 0.1,
                           exit_code_path: str = "") -> bool:
    """Issue #5300：等 stdout/stderr 写入稳定，确认后台进程输出写完。

    `exit.code` 只是「进程退出」哨兵，不保证 stdout/stderr 已 flush（写入顺序
    由 openagent-go 决定）。这里以文件大小在 `settle_seconds` 内不再变化作为
    settle 判定，最多等 `timeout`。

    J4：当 `exit_code_path` 已就绪、但输出仍为空（大小恒 0）时，空文件稳定
    可能是「先写 exit.code、后 flush 输出」的 lag 假象（见 Issue #5300 原缺陷），
    不能据此提前收尾——继续轮询直到出现非空内容或预算耗尽，确保 lag > settle
    窗口时也能读到迟到的输出。始终返回 True（超时降级为按当前内容回读），
    不阻断命令结果。
    """
    if not stdout_path and not stderr_path:
        return True
    try:
        settle = max(0.0, float(settle_seconds))
        deadline = time.monotonic() + max(0.0, float(timeout))
        interval = max(0.01, float(poll_interval or 0.1))
    except (TypeError, ValueError):
        return True
    pending_exit = bool(exit_code_path) and exit_code_ready(exit_code_path)
    last_size = _output_size(stdout_path, stderr_path)
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(interval)
        cur_size = _output_size(stdout_path, stderr_path)
        now = time.monotonic()
        if cur_size != last_size:
            last_size = cur_size
            stable_since = now
            continue
        if pending_exit and cur_size == 0:
            # exit.code 已落盘但输出仍为空：可能是 flush 延迟，空文件稳定不算完成。
            continue
        if now - stable_since >= settle:
            return True
    return True


def read_process_output(stdout_path: str = "", stderr_path: str = "",
                        exit_code_path: str = "",
                        lines: int = DEFAULT_OUTPUT_TAIL_LINES,
                        wait: bool = False, wait_timeout: float = 0.0,
                        poll_interval: float = 0.1) -> dict:
    """Issue #5054：长命令落盘结果的结构化回读。

    返回 `{exit_code, stdout_tail, stderr_tail, log_path, completed}`：
    - `exit_code`：exit.code 文件解析值（int），进程仍在运行/不可读时为 None；
    - `stdout_tail`/`stderr_tail`：尾部 N 行（默认 20）；
    - `log_path`：stdout.log 路径（无 stdout 路径时回退 stderr.log）；
    - `completed`：exit.code 是否已可读（Issue #5300 完成哨兵）。

    Issue #5300：`wait=True` 时先等 exit.code 落盘，再等 stdout/stderr settle，
    然后才回读。等待总预算以 `wait_timeout` 为上限：settle 复用 exit.code 等待
    后的剩余预算（不再额外叠加一个 `_OUTPUT_SETTLE_TIMEOUT`，避免总耗时接近
    2× 上限）。exit.code 未就绪（等待超时）时不追加 settle，直接按当前内容
    回读并标记 `completed=False`。`completed` 与 `exit_code` 同源计算，不会
    出现「completed=False 但 exit_code 非 None」的竞态。任何字段读取失败都
    降级为空值，不阻断命令结果。
    """
    exit_code = _read_exit_code(exit_code_path)
    if wait and wait_timeout:
        try:
            budget = max(float(wait_timeout), 0.0)
        except (TypeError, ValueError):
            budget = 0.0
        budget_start = time.monotonic()
        if exit_code is None:
            wait_for_exit_code(exit_code_path, budget, poll_interval)
            exit_code = _read_exit_code(exit_code_path)
        if exit_code is not None:
            # exit.code 先于 flush 落盘时，等输出文件稳定后再回读；settle 复用
            # 同一份等待预算的剩余部分。
            remaining = max(0.0, budget - (time.monotonic() - budget_start))
            settle_timeout = min(_OUTPUT_SETTLE_TIMEOUT, remaining)
            wait_for_output_settle(stdout_path, stderr_path,
                                   timeout=settle_timeout,
                                   poll_interval=poll_interval,
                                   exit_code_path=exit_code_path)
            exit_code = _read_exit_code(exit_code_path)
    result = {
        "exit_code": exit_code,
        "stdout_tail": tail_lines(stdout_path, lines),
        "stderr_tail": tail_lines(stderr_path, lines),
        "log_path": stdout_path or stderr_path,
        "completed": exit_code is not None,
    }
    return result


class TaskResourceStack:
    """Per-task resource container. Registers overlays, procs, tmp patterns.

    Usage:
        res = TaskResourceStack(task_id, cwd)
        res.track_overlay("/tmp/hermes-acp-xxx")
        res.track_proc(proc)
        res.track_tmp_pattern("/tmp/tf-deploy-*")
        # ... execute task ...
        res.dispose()  # cleanup everything (idempotent)
    """

    def __init__(self, task_id: str = "", cwd: str = ""):
        self.task_id = task_id
        self.cwd = cwd
        self._stack = contextlib.ExitStack()
        self._overlays: list[str] = []
        self._procs: list = []
        self._tmp_patterns: list[str] = []
        # Issue #516 M2：进度快照（checkpoint）——终态 dispose 时清理快照文件；
        # 超时取消路径不走 dispose（CancelledError 非法路径），快照保留供自动重试续跑。
        self._checkpoints: list = []
        # Issue #5054：长命令进程输出（stdout/stderr/exit.code 路径），供尾部回显。
        self._process_outputs: list[dict] = []
        self._disposed = False

    def track_overlay(self, path: str):
        """Register a per-task HERMES_HOME overlay dir for cleanup."""
        self._overlays.append(path)

    def track_proc(self, proc):
        """Register a subprocess for tracking + termination on dispose."""
        self._procs.append(proc)
        try:
            from src.domains.runtime.engine.executor import _track_proc
            _track_proc(proc)
        except Exception:
            pass

    def untrack_proc(self, proc):
        """Manually untrack a proc (after normal exit, before dispose)."""
        if proc in self._procs:
            self._procs.remove(proc)
        try:
            from src.domains.runtime.engine.executor import _untrack_proc
            _untrack_proc(proc)
        except Exception:
            pass

    def track_tmp_pattern(self, pattern: str):
        """Register a glob pattern for /tmp cleanup."""
        self._tmp_patterns.append(pattern)

    def track_checkpoint(self, ckpt):
        """Issue #516 M2：注册进度快照对象（dispose 时清理其落盘文件）。"""
        self._checkpoints.append(ckpt)

    def track_process_output(self, stdout_path: str = "", stderr_path: str = "",
                             exit_code_path: str = "") -> dict:
        """Issue #5054：登记长命令落盘输出路径（不改变落盘格式，仅登记待回读）。"""
        paths = {
            "stdout_path": stdout_path,
            "stderr_path": stderr_path,
            "exit_code_path": exit_code_path,
        }
        self._process_outputs.append(paths)
        return paths

    def read_process_output(self, stdout_path: str = "", stderr_path: str = "",
                            exit_code_path: str = "",
                            lines: int = DEFAULT_OUTPUT_TAIL_LINES,
                            wait: bool = False, wait_timeout: float = 0.0,
                            poll_interval: float = 0.1) -> dict:
        """Issue #5054/#5300：回读长命令输出尾部与退出码（进程执行结果结构化字段）。

        Issue #5300：`wait=True` 时先等 exit.code 落盘再回读，避免空输出。
        """
        return read_process_output(
            stdout_path, stderr_path, exit_code_path, lines,
            wait=wait, wait_timeout=wait_timeout, poll_interval=poll_interval,
        )

    def dispose(self, kill_procs: bool = True, keep_overlays: bool = False):
        """Release all tracked resources. Idempotent.

        keep_overlays: True 时保留 overlay 目录（用于 hermes ACP 稳定 iso_home，
        state.db 需持久化供下次 session/resume，chat-ctx-fix §方向一）。
        """
        if self._disposed:
            return
        self._disposed = True

        # 1. Terminate tracked procs still alive
        if kill_procs:
            for proc in self._procs:
                self._kill_proc(proc)
                try:
                    from src.domains.runtime.engine.executor import _untrack_proc
                    _untrack_proc(proc)
                except Exception:
                    pass

        # 2. Remove overlay dirs (unless keep_overlays)
        if not keep_overlays:
            for path in self._overlays:
                try:
                    shutil.rmtree(path, ignore_errors=True)
                except Exception:
                    pass

        # 3. Clean tmp patterns
        for pattern in self._tmp_patterns:
            for path in glob.glob(pattern):
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    elif os.path.isfile(path):
                        os.remove(path)
                except Exception:
                    pass

        # 4. Remove checkpoint snapshot files (Issue #516 M2: terminal states
        #    no longer need resume; timeout-cancel path never reaches dispose)
        for ckpt in self._checkpoints:
            try:
                ckpt.clear()
            except Exception:
                pass

        # 5. 清空长命令输出登记表（Issue #5054：终态不再需要，避免残留状态）
        _outputs_count = len(self._process_outputs)
        self._process_outputs.clear()

        # 6. Close ExitStack
        try:
            self._stack.close()
        except Exception:
            pass

        log.info(
            f"TaskResourceStack disposed: task={self.task_id} "
            f"procs={len(self._procs)} overlays={len(self._overlays)} "
            f"tmp_patterns={len(self._tmp_patterns)} checkpoints={len(self._checkpoints)} "
            f"process_outputs={_outputs_count}"
        )

    def _kill_proc(self, proc):
        """SIGTERM -> 3s grace -> SIGKILL."""
        try:
            if hasattr(proc, "poll") and proc.poll() is not None:
                return  # already exited
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except Exception:
                    proc.kill()
        except Exception:
            pass

    # ===== Issue #134: 健康度查询接口（增强层，不改派发语义）=====

    def get_engine_health(self, runtime_id: int) -> dict:
        """查询单个引擎的健康度数据（委托 health_scorer 模块）。

        返回 {health_score, total_tasks, failed_tasks, consecutive_failures, ...}
        """
        try:
            from src.domains.runtime.engine.health_scorer import get_health_score
            return get_health_score(runtime_id)
        except Exception:
            return {"health_score": 100, "total_tasks": 0, "failed_tasks": 0,
                    "consecutive_failures": 0, "failure_rate": 0.0}

    def is_engine_healthy(self, runtime_id: int) -> bool:
        """判断引擎是否健康（健康分 >= 阈值）。"""
        try:
            from src.domains.runtime.engine.health_scorer import is_healthy
            return is_healthy(runtime_id)
        except Exception:
            return True  # 模块异常时不阻塞派发

    def filter_healthy_engines(self, runtime_ids: list[int]) -> list[int]:
        """从候选引擎列表中过滤健康的（增强层入口）。

        全部不健康时降级兜底取最优机器，始终返回非空列表（只要输入非空）。
        """
        try:
            from src.domains.runtime.engine.health_scorer import filter_or_fallback
            return filter_or_fallback(runtime_ids)
        except Exception:
            return list(runtime_ids)  # 模块异常时不过滤（不阻塞派发）
