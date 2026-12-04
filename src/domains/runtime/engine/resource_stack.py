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


def read_process_output(stdout_path: str = "", stderr_path: str = "",
                        exit_code_path: str = "",
                        lines: int = DEFAULT_OUTPUT_TAIL_LINES) -> dict:
    """Issue #5054：长命令落盘结果的结构化回读。

    返回 `{exit_code, stdout_tail, stderr_tail, log_path}`：
    - `exit_code`：exit.code 文件解析值（int），进程仍在运行/不可读时为 None；
    - `stdout_tail`/`stderr_tail`：尾部 N 行（默认 20）；
    - `log_path`：stdout.log 路径（无 stdout 路径时回退 stderr.log）。
    任何字段读取失败都降级为空值，不阻断命令结果。
    """
    return {
        "exit_code": _read_exit_code(exit_code_path),
        "stdout_tail": tail_lines(stdout_path, lines),
        "stderr_tail": tail_lines(stderr_path, lines),
        "log_path": stdout_path or stderr_path,
    }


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
                            lines: int = DEFAULT_OUTPUT_TAIL_LINES) -> dict:
        """Issue #5054：回读长命令输出尾部与退出码（进程执行结果结构化字段）。"""
        return read_process_output(stdout_path, stderr_path, exit_code_path, lines)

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
