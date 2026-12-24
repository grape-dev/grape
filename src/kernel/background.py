"""Unified background-task wrapper: tracked handle + error sink + cooperative cancel.

请求路径上「提交后补一段异步动作」此前各自裸起 ``threading.Thread(...).start()``：
线程句柄当场丢弃、异常只落在线程 stderr、线程名与审计口径每处各写一遍。本模块把
这些收敛到一处：

- 句柄可保存/可等待/可查询（``BackgroundTask``），失败可观测；
- 异常统一 ``log.error`` 后交给调用方提供的 ``on_error`` 写既有审计/事件通道
  （本模块在 kernel 层，不得 import 任何 domain 实现）；
- 需要长轮询的 worker 函数可以声明 ``stop_event`` 形参拿到协作式取消信号，
  不再只能靠总超时退出。

为什么放在 kernel：mgmt / runtime 两侧都要用；kernel 只能向下依赖，两个域都允许
import kernel（架构约束 R1/R2 只禁止 kernel 反向依赖 domains/api）。
"""
from __future__ import annotations

import inspect
import threading
from typing import Any, Callable

from src.kernel.config import log
from src.kernel.env_values import env_int

# 活跃句柄上限：只是为了不让极端情况下的任务堆积无界占用内存；超限仍然执行
# 任务，只是不再纳入句柄集合（并在日志里留一条 warning）。
# 值 = 256；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（仅是句柄追踪上限，
#   任务本身不受影响）；实测状态：未测（后台任务并发峰值实测后定档，见 §10.22.13）。
# env BACKGROUND_MAX_TRACKED：空白/非法回落 256，<1 夹紧。
_MAX_TRACKED = 256


def max_tracked() -> int:
    """活跃句柄追踪上限（调用时解析 env ``BACKGROUND_MAX_TRACKED``）。"""
    return env_int("BACKGROUND_MAX_TRACKED", _MAX_TRACKED, minimum=1)

_tasks: "dict[int, BackgroundTask]" = {}
_tasks_lock = threading.Lock()


class BackgroundTask:
    """一次后台任务的句柄：线程对象 + 协作式取消事件。"""

    def __init__(self, thread: threading.Thread, stop_event: threading.Event,
                 name: str) -> None:
        self.thread = thread
        self.stop_event = stop_event
        self.name = name

    def cancel(self) -> None:
        """请求协作式取消（只置事件，不杀线程；任务自己决定何时退出）。"""
        self.stop_event.set()

    def join(self, timeout: float | None = None) -> bool:
        """等待任务结束；返回线程是否已结束（超时返回 False）。"""
        self.thread.join(timeout)
        return not self.thread.is_alive()

    @property
    def alive(self) -> bool:
        return self.thread.is_alive()


def _accepts_stop_event(fn: Callable[..., Any]) -> bool:
    """函数是否显式接受 ``stop_event`` 形参（据此决定是否注入取消信号）。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "stop_event" in params


def spawn_background(fn: Callable[..., Any], *args: Any, name: str = "",
                     on_error: "Callable[[BaseException, str], None] | None" = None,
                     **kwargs: Any) -> BackgroundTask:
    """在 daemon 线程上运行 ``fn(*args, **kwargs)`` 并返回可追踪句柄。

    ``on_error(exc, name)`` 由调用方提供，用来把失败写进既有的审计/事件通道；
    它自己抛异常也只降级为 warning，不影响线程退出与主流程。任务函数若声明了
    ``stop_event`` 形参，则注入一个 ``threading.Event`` 供协作式取消。
    """
    stop_event = threading.Event()
    if _accepts_stop_event(fn):
        kwargs.setdefault("stop_event", stop_event)
    task_name = name or getattr(fn, "__name__", "background-task")
    thread = threading.Thread(target=_run_guard, args=(fn, args, kwargs, task_name,
                                                      stop_event, on_error),
                              name=task_name[:60], daemon=True)
    task = BackgroundTask(thread, stop_event, task_name)
    with _tasks_lock:
        _max_tracked = max_tracked()
        if len(_tasks) >= _max_tracked:
            log.warning(f"background task tracking saturated ({_max_tracked}); "
                        f"task={task_name} runs untracked")
        else:
            _tasks[id(thread)] = task
    try:
        thread.start()
    except Exception:
        # 线程没起来就不要留下「永远 running」的句柄。
        with _tasks_lock:
            _tasks.pop(id(thread), None)
        raise
    return task


def _run_guard(fn: Callable[..., Any], args: tuple, kwargs: dict, name: str,
               stop_event: threading.Event,
               on_error: "Callable[[BaseException, str], None] | None") -> None:
    """线程入口：执行任务，吞掉并留痕异常，最后清理句柄。

    这是「不再裸起线程」的核心：业务函数不再需要自己 try/except 兜底，异常也不会
    因为线程结束而消失。
    """
    try:
        fn(*args, **kwargs)
    except BaseException as exc:  # noqa: BLE001 - 后台异常必须留痕后终止该线程
        log.error(f"background task failed name={name}: {exc}")
        if on_error is not None:
            try:
                on_error(exc, name)
            except Exception as sink_exc:  # noqa: BLE001 - 留痕失败不得再次炸线程
                log.warning(f"background task error sink failed name={name}: {sink_exc}")
    finally:
        with _tasks_lock:
            _tasks.pop(id(threading.current_thread()), None)


def active_tasks() -> list[BackgroundTask]:
    """当前仍在执行/尚未清理的后台任务句柄（诊断与测试用）。"""
    with _tasks_lock:
        return list(_tasks.values())