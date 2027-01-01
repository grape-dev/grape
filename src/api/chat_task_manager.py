import threading
import time
import asyncio
import json
from collections import deque
from typing import Callable, Generator, Any
from src.kernel.config import log


class ChatTask:

    def __init__(self, task_id: str, conv_id: str, user_id: str, username: str):
        self.task_id = task_id
        self.conv_id = conv_id
        self.user_id = user_id
        self.username = username
        self.status = "running"
        self.events: deque[str] = deque(maxlen=500)
        self.subscribers: list[tuple[asyncio.Queue, asyncio.AbstractEventLoop]] = []
        self.created_at = time.time()
        self.finished_at = 0.0
        self.final_text = ""
        self.structured_result = None
        self.error = ""
        self.error_code = ""
        self._lock = threading.Lock()
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self, reason: str = "", cause: str = "stop") -> bool:
        with self._lock:
            if self._cancelled:
                return False
            was_running = self.status == "running"
            if not was_running:
                return False
            self._cancelled = True
            self.status = "cancelled"
            if reason:
                self.error = reason
        sse_line = json.dumps({"type": "cancelled", "text": "", "cause": cause},
                              ensure_ascii=False)
        self.events.append(sse_line)
        with self._lock:
            subs = list(self.subscribers)
        for q, loop in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, sse_line)
            except Exception:
                pass
        self.notify_done()
        log.info(f"[ChatTaskManager] task cancelled task={self.task_id} reason={reason[:100]}")
        return True

    def mark_cancelled(self):
        with self._lock:
            if self.status == "running":
                self.status = "cancelled"

    def add_subscriber(self, q: asyncio.Queue, loop: asyncio.AbstractEventLoop):
        with self._lock:
            self.subscribers.append((q, loop))

    def remove_subscriber(self, q: asyncio.Queue):
        with self._lock:
            self.subscribers = [(sq, sl) for sq, sl in self.subscribers if sq is not q]

    def push_event(self, evt_type: str, data: Any):
        if self.cancelled:
            return
        if isinstance(data, str):
            text = data
            payload = {"type": evt_type, "text": text}
        elif isinstance(data, dict):
            text = data.get("text", str(data))
            payload = {"type": evt_type, "text": text}
            for _k in ("error_code", "category", "upstream_status", "elapsed_ms",
                       "retryable", "can_resume", "cause", "structured_result"):
                if _k in data:
                    payload[_k] = data[_k]
            if evt_type == "done" and data.get("structured_result") is not None:
                with self._lock:
                    self.structured_result = data.get("structured_result")
        else:
            text = str(data)
            payload = {"type": evt_type, "text": text}
        if evt_type == "text" and text:
            with self._lock:
                self.final_text += text
        sse_line = json.dumps(payload, ensure_ascii=False)
        self.events.append(sse_line)
        with self._lock:
            subs = list(self.subscribers)
        for q, loop in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, sse_line)
            except Exception:
                pass

    def notify_done(self):
        with self._lock:
            subs = list(self.subscribers)
        for q, loop in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, None)
            except Exception:
                pass
        with self._lock:
            self.subscribers.clear()


class ChatTaskManager:

    _tasks: dict[str, ChatTask] = {}
    _lock = threading.Lock()
    _semaphore = threading.Semaphore(20)
    _cleanup_started = False

    @classmethod
    def _ensure_cleanup(cls):
        if cls._cleanup_started:
            return
        cls._cleanup_started = True

        def _cleanup_loop():
            while True:
                time.sleep(30 * 60)
                cls._cleanup_stale()

        t = threading.Thread(target=_cleanup_loop, daemon=True)
        t.start()

    @classmethod
    def _cleanup_stale(cls):
        cutoff = time.time() - 30 * 60
        with cls._lock:
            stale = [
                tid for tid, t in cls._tasks.items()
                if t.status != "running" and t.finished_at > 0 and t.finished_at < cutoff
            ]
            for tid in stale:
                del cls._tasks[tid]
        if stale:
            log.info(f"ChatTaskManager cleanup {len(stale)} stale tasks")

    @classmethod
    def register_idle(cls, task_id: str, conv_id: str, user_id: str, username: str) -> ChatTask:
        cls._ensure_cleanup()
        with cls._lock:
            task = cls._tasks.get(task_id)
            if task:
                return task
            task = ChatTask(task_id, conv_id, user_id, username)
            cls._tasks[task_id] = task
        return task

    @classmethod
    def publish(cls, task_id: str, evt_type: str, data: Any):
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return
        if evt_type == "error" and isinstance(data, dict):
            task.error_code = str(data.get("error_code") or data.get("category") or "")
        task.push_event(evt_type, data)

    @classmethod
    def cancel(cls, task_id: str, reason: str = "", cause: str = "stop") -> bool:
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return False
        return task.cancel(reason, cause=cause)

    @classmethod
    def finish_external(cls, task_id: str, final_text: str = "", error: str = ""):
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return
        task.final_text = final_text or task.final_text
        if error:
            task.error = error
        if final_text:
            task.status = "done"
        elif error:
            task.status = "error"
        else:
            task.status = "done"
        task.finished_at = time.time()
        task.notify_done()
        log.info(f"[ChatTaskManager] external task finished task={task_id} status={task.status} "
                 f"text_len={len(task.final_text)}")

    @classmethod
    def submit(cls, task_id: str, conv_id: str, user_id: str, username: str,
               agent_fn: Callable[[], Generator]) -> ChatTask:
        cls._ensure_cleanup()
        with cls._lock:
            task = ChatTask(task_id, conv_id, user_id, username)
            cls._tasks[task_id] = task

        t = threading.Thread(target=cls._run, args=(task, agent_fn), daemon=True,
                           name=f"chat-agent-{task_id}")
        t.start()
        return task

    @classmethod
    def _run(cls, task: ChatTask, agent_fn: Callable[[], Generator]):
        if not cls._semaphore.acquire(blocking=True, timeout=30):
            cls._set_error(task, "并发超限（信号量获取超时）")
            return
        log.info(f"[ChatTaskManager] agent_worker starting task={task.task_id} conv={task.conv_id}")
        try:
            gen = agent_fn()
            terminate = False
            for evt_type, data in gen:
                if task.cancelled:
                    terminate = True
                    break
                task.push_event(evt_type, data)
                if evt_type == "done":
                    if isinstance(data, dict):
                        task.final_text = data.get("text", "")
                        if data.get("structured_result") is not None:
                            task.structured_result = data.get("structured_result")
                    elif isinstance(data, str):
                        task.final_text = data
                    if task.final_text:
                        task.status = "done"
                    elif task.error:
                        task.status = "error"
                    else:
                        task.status = "done"
                    break
                elif evt_type == "cancelled":
                    if isinstance(data, dict) and data.get("text"):
                        task.final_text = str(data.get("text"))
                    elif isinstance(data, str) and data:
                        task.final_text = data
                    task.mark_cancelled()
                    terminate = True
                    break
                elif evt_type == "error":
                    if isinstance(data, dict):
                        task.error = str(data.get("text", data))
                        task.error_code = str(data.get("error_code") or "")
                    else:
                        task.error = str(data)
                        task.error_code = ""
                    if task.status != "done":
                        task.status = "error"
            if terminate:
                try:
                    gen.close()
                except Exception:
                    pass
            if task.cancelled:
                task.mark_cancelled()
            if task.status == "running":
                task.status = "done" if task.final_text else "error"
        except Exception as e:
            import traceback
            log.warning(f"[ChatTaskManager] agent_worker EXC: {e}\n{traceback.format_exc()}")
            cls._set_error(task, str(e))
        finally:
            cls._semaphore.release()
            task.finished_at = time.time()
            task.notify_done()
            log.info(f"[ChatTaskManager] agent_worker finished task={task.task_id} status={task.status} "
                     f"text_len={len(task.final_text)}")

    @classmethod
    def _set_error(cls, task: ChatTask, error: str):
        task.error = error
        task.status = "error"
        task.push_event("error", error)

    @classmethod
    def subscribe(cls, task_id: str, loop: asyncio.AbstractEventLoop) -> tuple[asyncio.Queue | None, ChatTask | None]:
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return None, None

        q: asyncio.Queue = asyncio.Queue()
        for evt in task.events:
            q.put_nowait(evt)
        if task.status != "running":
            q.put_nowait(None)
            return q, task
        task.add_subscriber(q, loop)
        return q, task

    @classmethod
    def get_status(cls, task_id: str) -> dict | None:
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return None
        return {
            "status": task.status,
            "text": task.final_text,
            "structured_result": task.structured_result,
            "error": task.error,
            "error_code": task.error_code,
        }

    @classmethod
    def unsubscribe(cls, task_id: str, q: asyncio.Queue):
        with cls._lock:
            task = cls._tasks.get(task_id)
        if task:
            task.remove_subscriber(q)
