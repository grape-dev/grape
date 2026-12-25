"""Chat Agent 内存任务管理器 — submit/stream 分离 + 缓冲重放。

学习 Admin AI AiTaskManager 机制：
1. submit 启动后台线程执行 agent，立即返回
2. SSE 订阅可断开重连 — 先重放内存缓冲，再实时追加
3. 任务完成写 DB（finally 保证），释放信号量
4. 30 分钟定时清理已完成任务

线程安全设计：
- _tasks / _lock: 全局任务表 + 读写锁
- ChatTask.events: deque 线程安全 append
- ChatTask.subscribers: list，通过 _lock 保护
- asyncio.Queue.put_nowait 通过 loop.call_soon_threadsafe 跨线程调用
"""
import threading
import time
import asyncio
import json
from collections import deque
from typing import Callable, Generator, Any
from src.kernel.config import log


class ChatTask:
    """单个 chat 任务的内存状态"""

    def __init__(self, task_id: str, conv_id: str, user_id: str, username: str):
        self.task_id = task_id
        self.conv_id = conv_id
        self.user_id = user_id
        self.username = username
        self.status = "running"  # running / done / error
        self.events: deque[str] = deque(maxlen=500)  # SSE 事件缓冲（JSON 字符串）
        self.subscribers: list[tuple[asyncio.Queue, asyncio.AbstractEventLoop]] = []
        self.created_at = time.time()
        self.finished_at = 0.0
        self.final_text = ""
        self.error = ""
        self.error_code = ""
        self._lock = threading.Lock()
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self, reason: str = "", cause: str = "stop") -> bool:
        """终止当前一轮任务（Issue #442 撤回 / Issue #7346 停止）。

        置 cancelled 标志 → 后续 push_event/publish 全部丢弃（不再输出状态更新）；
        推送一条 cancelled 终态事件供 SSE 订阅方感知，并通知完成。
        cause 区分终止来源（stop/recall）：撤回删除回复、停止保留并标注，前端据 cause
        决定是否定格「已停止」，避免撤回被误显示为停止。
        仅当任务由 running 转入 cancelled 时返回 True；已终态或重复取消返回 False。
        """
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
        # 仅通知终止；回复正文由调用方的 cancelled 事件（停止）或重连后的 DB 兜底携带，
        # reason 只进 error 诊断，不在 text 里冒充正文。
        sse_line = json.dumps({"type": "cancelled", "text": "", "cause": cause},
                              ensure_ascii=False)
        self.events.append(sse_line)
        # push_event 已被 cancelled 屏蔽 → 手动 flush cancelled 事件给在线订阅者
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
        """把运行中的任务收敛为 cancelled 终态（不推送事件；终态事件由执行侧 yield）。"""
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
        """事件 → 缓冲 + flush 到所有 subscribers（线程安全）"""
        # Issue #442: 任务被撤回取消后丢弃一切后续事件（不再输出状态更新）
        if self.cancelled:
            return
        # 序列化为 SSE data 行
        if isinstance(data, str):
            text = data
            payload = {"type": evt_type, "text": text}
        elif isinstance(data, dict):
            text = data.get("text", str(data))
            payload = {"type": evt_type, "text": text}
            # Issue #6009：透传稳定错误类别/上游响应码/耗时，前端按类别渲染专属提示。
            for _k in ("error_code", "category", "upstream_status", "elapsed_ms",
                       "retryable", "can_resume", "cause"):
                if _k in data:
                    payload[_k] = data[_k]
        else:
            text = str(data)
            payload = {"type": evt_type, "text": text}
        # Issue #7346：停止时 get_status/SSE 仍能拿到已输出的部分内容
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
                pass  # subscriber 可能已关闭

    def notify_done(self):
        """通知所有 subscribers 任务完成"""
        with self._lock:
            subs = list(self.subscribers)
        for q, loop in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, None)  # None = 结束信号
            except Exception:
                pass
        with self._lock:
            self.subscribers.clear()


class ChatTaskManager:
    """内存任务管理器 — submit/stream 分离 + 缓冲重放"""

    _tasks: dict[str, ChatTask] = {}
    _lock = threading.Lock()
    _semaphore = threading.Semaphore(20)  # 并发限制
    _cleanup_started = False

    @classmethod
    def _ensure_cleanup(cls):
        """启动定时清理线程（只启动一次）"""
        if cls._cleanup_started:
            return
        cls._cleanup_started = True

        def _cleanup_loop():
            while True:
                time.sleep(30 * 60)  # 30 分钟
                cls._cleanup_stale()

        t = threading.Thread(target=_cleanup_loop, daemon=True)
        t.start()

    @classmethod
    def _cleanup_stale(cls):
        """清理 30 分钟前已完成的任务"""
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
        """登记一个由外部驱动的事件缓冲任务（不启动后台线程）。

        feishu-chat-stream-unified-design.md Step 2：
        handler 自身异步迭代 consume_stream_async（原生 await 语义），直接把每个事件
        `publish` 进这里登记的 ChatTask，Web 端 `chat_task_stream` 即可通过
        `subscribe` 重放缓冲 + 实时追加（与 ChatTaskManager.submit 同构）。
        """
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
        """外部驱动的任务事件写入（缓冲 + flush subscribers）。

        与 submit 后台线程的 push_event 语义一致：Web 端 chat_task_stream
        subscribe 后实时收到该事件；无订阅者时仅进缓冲供后续重放。
        """
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return
        if evt_type == "error" and isinstance(data, dict):
            task.error_code = str(data.get("error_code") or data.get("category") or "")
        task.push_event(evt_type, data)

    @classmethod
    def cancel(cls, task_id: str, reason: str = "", cause: str = "stop") -> bool:
        """终止一个运行中/已登记的任务（Issue #442 撤回 / Issue #7346 停止）。

        direct 模式：置 cancelled 标志，_run 迭代侧感知后 break + close generator；
        external 驱动（register_idle/publish）：publish 后续事件被丢弃。
        返回是否存在该任务。
        """
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return False
        return task.cancel(reason, cause=cause)

    @classmethod
    def finish_external(cls, task_id: str, final_text: str = "", error: str = ""):
        """外部驱动结束时写终态 + 通知 subscribers（对齐 _run 的收尾逻辑）。"""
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
        """启动后台 agent 线程，立即返回 ChatTask。

        agent_fn 是一个 generator，yield (evt_type, data) 事件。
        """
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
        """后台线程：执行 agent_fn，事件推入缓冲 + subscribers"""
        if not cls._semaphore.acquire(blocking=True, timeout=30):
            cls._set_error(task, "并发超限（信号量获取超时）")
            return
        log.info(f"[ChatTaskManager] agent_worker starting task={task.task_id} conv={task.conv_id}")
        try:
            gen = agent_fn()
            terminate = False
            for evt_type, data in gen:
                # Issue #442: 消息撤回 → 停止消费事件，close 触发 agent_fn 的 finally（撤回感知收尾）
                if task.cancelled:
                    terminate = True
                    break
                task.push_event(evt_type, data)
                if evt_type == "done":
                    if isinstance(data, dict):
                        task.final_text = data.get("text", "")
                    elif isinstance(data, str):
                        task.final_text = data
                    # done 有有效文本 → 覆盖 error 状态；done 无文本但有 error → 保留 error
                    if task.final_text:
                        task.status = "done"
                    elif task.error:
                        task.status = "error"
                    else:
                        task.status = "done"
                    break
                elif evt_type == "cancelled":
                    # Issue #7346：跨主控停止由归属主控补发 cancelled 终态事件；
                    # 状态收口与 ChatTask.cancel 同走 mark_cancelled（同一把锁、单一写入者）。
                    if isinstance(data, dict) and data.get("text"):
                        task.final_text = str(data.get("text"))
                    elif isinstance(data, str) and data:
                        task.final_text = data
                    task.mark_cancelled()
                    terminate = True
                    break
                elif evt_type == "error":
                    # 不 break — 让 agent_fn 继续执行到 done，
                    # 使 stream_agent 内部的 session 失效重试逻辑有机会生效。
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
            # agent_fn 正常结束但未发 done → 收集到的文本作为结果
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
        """订阅任务输出 — 返回 (queue, task)。

        先重放缓冲，再实时追加。
        - 内存有任务 → 重放 events + 加入 subscribers
        - 内存无任务 → 返回 (None, None)，调用方走 DB 兜底
        """
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return None, None

        q: asyncio.Queue = asyncio.Queue()
        # 重放缓冲
        for evt in task.events:
            q.put_nowait(evt)
        if task.status != "running":
            # 已完成 → 重放后发结束信号
            q.put_nowait(None)
            return q, task
        # 运行中 → 加入 subscribers 接收后续事件
        task.add_subscriber(q, loop)
        return q, task

    @classmethod
    def get_status(cls, task_id: str) -> dict | None:
        """查询任务状态（内存优先）。

        返回 {"status", "text", "error"} 或 None（内存无）。
        """
        with cls._lock:
            task = cls._tasks.get(task_id)
        if not task:
            return None
        return {
            "status": task.status,
            "text": task.final_text,
            "error": task.error,
            "error_code": task.error_code,
        }

    @classmethod
    def unsubscribe(cls, task_id: str, q: asyncio.Queue):
        """SSE 连接断开时移除 subscriber（防止 push 到已关闭的 queue）"""
        with cls._lock:
            task = cls._tasks.get(task_id)
        if task:
            task.remove_subscriber(q)
