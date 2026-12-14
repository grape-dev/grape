import contextlib
import glob
import logging
import os
import re
import shutil
import signal
import time

log = logging.getLogger("devops-bot")

# Issue #5054：长命令尾部回显默认行数（可经 HWCLOUD_OUTPUT_TAIL_LINES 覆盖）。
DEFAULT_OUTPUT_TAIL_LINES = 20
_TAIL_CHUNK = 8192
_TAIL_MAX_BYTES = 1024 * 1024

# Issue #6260：后台化命令回读结果的状态口径。空输出不得当成成功，仍在运行也不能
# 退化成与失败同义的「未知」。
PROCESS_STATUS_RUNNING = "running"
PROCESS_STATUS_SUCCESS = "success"
PROCESS_STATUS_FAILURE = "failure"
PROCESS_STATUS_UNKNOWN = "unknown"

# Issue #6260：摘要只在输出足够大（尾部 N 行可能漏掉关键行）时生成，避免每轮回读
# 都扫大文件。只读尾部有限字节——关键行（refs 更新、错误、守卫阻断）总在末尾附近。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：既有常量（Issue #6260 后台化命令回读摘要阈值），非本批新增
#   2. 上游约束：无——本服务自管；无 env 覆盖，改值须发版
#   3. 影响面：摘要生成的最小输出大小；输出小于此值不生成摘要，避免每轮回读
#      都扫大文件；过大→小输出也漏掉关键行，过小→频繁扫描开销
#   4. 回退路径：无 env 覆盖——模块导入期常量，改值须发版
#   5. 定案证据：<undecided: 需要后台命令输出大小分布与关键行位置实测来收敛
#      阈值（过小→频繁摘要扫描开销，过大→小输出漏掉关键行）>
_SUMMARY_MIN_BYTES = 64 * 1024
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：既有常量（Issue #6260 摘要扫描窗口上限），非本批新增
#   2. 上游约束：无——本服务自管；无 env 覆盖，改值须发版
#   3. 影响面：摘要扫描的最大字节数；只读尾部此范围内寻找关键行
#      （refs 更新、错误、守卫阻断）；过大→扫描开销增大，过小→漏掉末尾关键行
#   4. 回退路径：无 env 覆盖——模块导入期常量，改值须发版
#   5. 定案证据：<undecided: 需要后台命令输出尾部关键行分布实测来收敛窗口
#      （过小→关键行在扫描窗口外被漏掉，过大→单次扫描 IO 开销增大）>
_SUMMARY_SCAN_BYTES = 256 * 1024
_BRANCH_GUARD_RE = re.compile(
    r"branch-guard|push blocked|blocked push|pre-push.*(?:block|reject)", re.IGNORECASE)
_FAILURE_RE = re.compile(
    r"^\s*(?:fatal|error|remote: error|! \[rejected\]|rejected)\b", re.IGNORECASE)
# refs 更新行形如 `abc..def  HEAD -> feat/x` / `* [new branch]  foo -> foo`；
# 只认 `->` 两侧为 ref 形态、up-to-date 与 new ref 标记，避免命中提交说明里的省略号。
_SUCCESS_RE = re.compile(
    r"(?:everything up-to-date"
    r"|\[new (?:branch|tag)\]"
    r"|[\w./-]+\s+->\s+[\w./-]+)",
    re.IGNORECASE)


def tail_lines(path: str, lines: int = DEFAULT_OUTPUT_TAIL_LINES) -> str:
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
        log.debug(f"exit.code not numeric: {raw!r} ({path})")
        return None


def exit_code_ready(exit_code_path: str) -> bool:
    return bool(exit_code_path) and _read_exit_code(exit_code_path) is not None


def wait_for_exit_code(exit_code_path: str, timeout: float = 0.0,
                       poll_interval: float = 0.1) -> bool:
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
            continue
        if now - stable_since >= settle:
            return True
    return True


def _running_status(process_status: str) -> bool:
    state = (process_status or "").strip().lower()
    return any(k in state for k in ("running", "pending", "starting", "active"))


def classify_process_status(exit_code, completed=None, output_bytes: int = 0,
                            process_status: str = "") -> str:
    """把回读结果归一到 running / success / failure / unknown。

    空输出不能证明成功（openagent-go 可能先写 exit.code 再 flush），因此已结束、
    exit 0 但没有任何输出时返回 unknown；快照仍标记运行时返回 running，不与失败混淆。
    """
    if completed is None:
        completed = exit_code is not None
    if completed:
        if exit_code is None:
            return PROCESS_STATUS_UNKNOWN
        if exit_code == 0:
            return PROCESS_STATUS_SUCCESS if output_bytes > 0 else PROCESS_STATUS_UNKNOWN
        return PROCESS_STATUS_FAILURE
    if _running_status(process_status):
        return PROCESS_STATUS_RUNNING
    return PROCESS_STATUS_UNKNOWN


def _read_tail_text(path: str, max_bytes: int) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return ""
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001 - 尾读失败按无输出，留痕区分读故障与空文件
        log.debug(f"resource_stack: tail read failed path={path!r} "
                  f"max_bytes={max_bytes}: {e}")
        return ""


def summarize_output(stdout_path: str = "", stderr_path: str = "",
                     output_bytes: int = 0,
                     max_bytes: int = _SUMMARY_SCAN_BYTES) -> str:
    """为超大输出提取一条可判读关键行：守卫原因 > 失败错误行 > 成功 refs 行。"""
    if output_bytes < _SUMMARY_MIN_BYTES:
        return ""
    # stderr 优先：branch-guard / 传输错误都写 stderr。失败/成功行先沿 stderr 逆序
    # （取最后一条），再回退 stdout；不能把两路合并后整体逆序，否则 stdout 行会抢在
    # stderr 之前命中，与「stderr 优先」相悖。
    stderr_lines = [ln.strip() for ln in
                    _read_tail_text(stderr_path, max_bytes).splitlines() if ln.strip()]
    stdout_lines = [ln.strip() for ln in
                    _read_tail_text(stdout_path, max_bytes).splitlines() if ln.strip()]
    if not stderr_lines and not stdout_lines:
        return ""
    for line in stderr_lines + stdout_lines:
        if _BRANCH_GUARD_RE.search(line):
            return line
    for line in reversed(stderr_lines):
        if _FAILURE_RE.search(line):
            return line
    for line in reversed(stdout_lines):
        if _FAILURE_RE.search(line):
            return line
    for line in reversed(stderr_lines):
        if _SUCCESS_RE.search(line):
            return line
    for line in reversed(stdout_lines):
        if _SUCCESS_RE.search(line):
            return line
    return ""


def read_process_output(stdout_path: str = "", stderr_path: str = "",
                        exit_code_path: str = "",
                        lines: int = DEFAULT_OUTPUT_TAIL_LINES,
                        wait: bool = False, wait_timeout: float = 0.0,
                        poll_interval: float = 0.1,
                        process_status: str = "") -> dict:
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
    output_bytes = _output_size(stdout_path, stderr_path)
    result["output_bytes"] = output_bytes
    result["status"] = classify_process_status(
        exit_code, result["completed"], output_bytes, process_status)
    result["summary"] = summarize_output(
        stdout_path, stderr_path, output_bytes)
    return result


class TaskResourceStack:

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
        self._process_outputs: list[dict] = []
        self._disposed = False

    def track_overlay(self, path: str):
        self._overlays.append(path)

    def track_proc(self, proc):
        self._procs.append(proc)
        try:
            from src.domains.runtime.engine.executor import _track_proc
            _track_proc(proc)
        except Exception:
            pass

    def untrack_proc(self, proc):
        if proc in self._procs:
            self._procs.remove(proc)
        try:
            from src.domains.runtime.engine.executor import _untrack_proc
            _untrack_proc(proc)
        except Exception:
            pass

    def track_tmp_pattern(self, pattern: str):
        self._tmp_patterns.append(pattern)

    def track_checkpoint(self, ckpt):
        self._checkpoints.append(ckpt)

    def track_process_output(self, stdout_path: str = "", stderr_path: str = "",
                             exit_code_path: str = "") -> dict:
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
                            poll_interval: float = 0.1,
                            process_status: str = "") -> dict:
        return read_process_output(
            stdout_path, stderr_path, exit_code_path, lines,
            wait=wait, wait_timeout=wait_timeout, poll_interval=poll_interval,
            process_status=process_status,
        )

    def dispose(self, kill_procs: bool = True, keep_overlays: bool = False):
        if self._disposed:
            return
        self._disposed = True

        if kill_procs:
            for proc in self._procs:
                self._kill_proc(proc)
                try:
                    from src.domains.runtime.engine.executor import _untrack_proc
                    _untrack_proc(proc)
                except Exception:
                    pass

        if not keep_overlays:
            for path in self._overlays:
                try:
                    shutil.rmtree(path, ignore_errors=True)
                except Exception:
                    pass

        for pattern in self._tmp_patterns:
            for path in glob.glob(pattern):
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    elif os.path.isfile(path):
                        os.remove(path)
                except Exception:
                    pass

        for ckpt in self._checkpoints:
            try:
                ckpt.clear()
            except Exception:
                pass

        _outputs_count = len(self._process_outputs)
        self._process_outputs.clear()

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
        try:
            if hasattr(proc, "poll") and proc.poll() is not None:
                return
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


    def get_engine_health(self, runtime_id: int) -> dict:
        try:
            from src.domains.runtime.engine.health_scorer import get_health_score
            return get_health_score(runtime_id)
        except Exception:
            return {"health_score": 100, "total_tasks": 0, "failed_tasks": 0,
                    "consecutive_failures": 0, "failure_rate": 0.0}

    def is_engine_healthy(self, runtime_id: int) -> bool:
        try:
            from src.domains.runtime.engine.health_scorer import is_healthy
            return is_healthy(runtime_id)
        except Exception:
            return True

    def filter_healthy_engines(self, runtime_ids: list[int]) -> list[int]:
        try:
            from src.domains.runtime.engine.health_scorer import filter_or_fallback
            return filter_or_fallback(runtime_ids)
        except Exception:
            return list(runtime_ids)
