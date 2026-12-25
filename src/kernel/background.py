from __future__ import annotations

import inspect
import threading
from typing import Any, Callable

from src.kernel.config import log
from src.kernel.env_values import env_int

_MAX_TRACKED = 256


def max_tracked() -> int:
    return env_int("BACKGROUND_MAX_TRACKED", _MAX_TRACKED, minimum=1)

_tasks: "dict[int, BackgroundTask]" = {}
_tasks_lock = threading.Lock()


class BackgroundTask:

    def __init__(self, thread: threading.Thread, stop_event: threading.Event,
                 name: str) -> None:
        self.thread = thread
        self.stop_event = stop_event
        self.name = name

    def cancel(self) -> None:
        self.stop_event.set()

    def join(self, timeout: float | None = None) -> bool:
        self.thread.join(timeout)
        return not self.thread.is_alive()

    @property
    def alive(self) -> bool:
        return self.thread.is_alive()


def _accepts_stop_event(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "stop_event" in params


def spawn_background(fn: Callable[..., Any], *args: Any, name: str = "",
                     on_error: "Callable[[BaseException, str], None] | None" = None,
                     **kwargs: Any) -> BackgroundTask:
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
        with _tasks_lock:
            _tasks.pop(id(thread), None)
        raise
    return task


def _run_guard(fn: Callable[..., Any], args: tuple, kwargs: dict, name: str,
               stop_event: threading.Event,
               on_error: "Callable[[BaseException, str], None] | None") -> None:
    try:
        fn(*args, **kwargs)
    except BaseException as exc:
        log.error(f"background task failed name={name}: {exc}")
        if on_error is not None:
            try:
                on_error(exc, name)
            except Exception as sink_exc:
                log.warning(f"background task error sink failed name={name}: {sink_exc}")
    finally:
        with _tasks_lock:
            _tasks.pop(id(threading.current_thread()), None)


def active_tasks() -> list[BackgroundTask]:
    with _tasks_lock:
        return list(_tasks.values())
