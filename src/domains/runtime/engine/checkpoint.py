from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from src.domains.runtime.engine.liveness import EFFECTIVE_PROGRESS_EVENT_TYPES

log = logging.getLogger("devops-bot")

#: 默认落盘间隔（秒）——超时被杀前至少有一个可用快照的粒度
DEFAULT_FLUSH_INTERVAL = 60.0

#: Issue #5471：进程内任务活跃度登记（task_id → 最近一次流式事件/心跳的 monotonic 时间）。
#: 外层看门狗分段等待时据此判断「是否有持续进度」，避免只读 60s 落盘粒度的快照文件
#: 而误判静默。与任务执行在同一个 worker 进程/事件循环，无需跨进程。
_ACTIVITY_TS: Dict[str, float] = {}
#: Issue #5471（QA 复审 Judgment）：任务最近一次流式事件类型 = 真实执行阶段。
#: 超时终态此前恒写 phase=timeout，看不出卡在哪个阶段；这里记录 step_start /
#: tool_use / text 等事件类型，作为 phase 透出（timeout 语义另由 timeout_reason 承载）。
_ACTIVITY_PHASE: Dict[str, str] = {}
#: Issue #6445：任务已完成 tool 调用数（provider 空响应/失败前登记）。续跑时随
#: progress_snapshot 透出，避免整单失败把已完成的工具工作一并丢弃。
#: 值带执行代次（task + 尝试序号）：登记与读取只在同代次内可见，回队后的新 attempt
#: 在尚未产生 tool 调用时不会被上一轮的落盘计数回填成本轮进度。
_ACTIVITY_TOOL_COUNT: Dict[str, Tuple[int, int]] = {}
_EFFECTIVE_PROGRESS_TS: Dict[str, float] = {}
_ACTIVITY_LOCK = threading.Lock()


def _attempt_of(value) -> int:
    """归一尝试序号（``agent_tasks.attempts``）；无法解析按 0。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def record_activity(task_id: str, ts: Optional[float] = None,
                    phase: Optional[str] = None) -> None:
    tid = str(task_id or "")
    if not tid:
        return
    _now = time.monotonic() if ts is None else float(ts)
    _phase = str(phase or "").strip().lower()
    _effective = bool(_phase) and _phase in EFFECTIVE_PROGRESS_EVENT_TYPES
    with _ACTIVITY_LOCK:
        _ACTIVITY_TS[tid] = _now
        if phase:
            _ACTIVITY_PHASE[tid] = str(phase)
        if _effective:
            _EFFECTIVE_PROGRESS_TS[tid] = _now


def last_activity_phase(task_id: str) -> str:
    tid = str(task_id or "")
    if not tid:
        return ""
    with _ACTIVITY_LOCK:
        return str(_ACTIVITY_PHASE.get(tid) or "")


def last_activity_age(task_id: str, now: Optional[float] = None) -> Optional[float]:
    tid = str(task_id or "")
    if not tid:
        return None
    with _ACTIVITY_LOCK:
        ts = _ACTIVITY_TS.get(tid)
    if ts is None:
        return None
    cur = time.monotonic() if now is None else float(now)
    return max(0.0, cur - ts)


def last_effective_progress_age(task_id: str,
                                now: Optional[float] = None) -> Optional[float]:
    tid = str(task_id or "")
    if not tid:
        return None
    with _ACTIVITY_LOCK:
        ts = _EFFECTIVE_PROGRESS_TS.get(tid)
    if ts is None:
        return None
    cur = time.monotonic() if now is None else float(now)
    return max(0.0, cur - ts)


def clear_activity(task_id: str) -> None:
    tid = str(task_id or "")
    if not tid:
        return
    with _ACTIVITY_LOCK:
        _ACTIVITY_TS.pop(tid, None)
        _ACTIVITY_PHASE.pop(tid, None)
        _ACTIVITY_TOOL_COUNT.pop(tid, None)
        _EFFECTIVE_PROGRESS_TS.pop(tid, None)


def record_tool_progress(task_id: str, tool_count: int, attempt: int = 0) -> None:
    """登记任务本轮已完成的 tool 调用数（Issue #6445）。

    provider 返回空内容时整轮失败，但先前 tool 调用已产生副作用；这里把计数留在
    进程内活跃度表，flush 时并入 progress_snapshot，续跑上下文据此保留完成工作。
    ``attempt`` 为该计数所属的执行代次；跨代次不继承。
    """
    tid = str(task_id or "")
    if not tid:
        return
    try:
        count = max(0, int(tool_count or 0))
    except (TypeError, ValueError):
        return
    with _ACTIVITY_LOCK:
        _ACTIVITY_TOOL_COUNT[tid] = (_attempt_of(attempt), count)


def clear_tool_progress(task_id: str) -> None:
    """清除本进程的任务 tool 进度登记（新 attempt 认领时调用）。

    认领点在服务端进程，执行计数登记在 worker 进程，本函数只清调用进程可见的登记；
    跨进程/重派场景的不继承由 ``attempt`` 代次比对承担，不依赖本函数。
    """
    tid = str(task_id or "")
    if not tid:
        return
    with _ACTIVITY_LOCK:
        _ACTIVITY_TOOL_COUNT.pop(tid, None)


def last_tool_count(task_id: str, attempt: Optional[int] = None) -> int:
    """任务本轮已完成 tool 调用数（进程内登记优先，回退落盘快照）。

    跨进程/重派场景（失败上报在服务端进程、执行在原 worker）进程内登记不可见，
    回读 checkpoint 文件 ``progress_snapshot.tool_count``，续跑时仍能保留完成工作。
    进程内登记为 0 是「本轮没有已完成 tool 调用」，不得回读落盘快照——那份快照可能是
    上一轮留下的计数，回读会把旧进度当成本轮工作。
    ``attempt`` 给出时按代次隔离：登记值只在其登记代次内可见；落盘快照只在
    快照代次与该 attempt 一致时才回退。未登记/代次不符/文件缺失/损坏 → 0。
    """
    tid = str(task_id or "")
    if not tid:
        return 0
    with _ACTIVITY_LOCK:
        registered = _ACTIVITY_TOOL_COUNT.get(tid)
    if registered is not None:
        reg_attempt, inproc = registered
        if attempt is None or reg_attempt == _attempt_of(attempt):
            return int(inproc or 0)
        return 0
    try:
        with open(checkpoint_path(tid), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0
    snap = data.get("progress_snapshot") if isinstance(data, dict) else None
    if not isinstance(snap, dict):
        return 0
    if attempt is not None and \
            _attempt_of(snap.get("attempt")) != _attempt_of(attempt):
        return 0
    try:
        return max(0, int(snap.get("tool_count") or 0))
    except (TypeError, ValueError):
        return 0


def checkpoint_progress_phase(task_id: str) -> str:
    return last_activity_phase(task_id) or "execution"


def checkpoint_progress_age(task_id: str, now: Optional[float] = None) -> Optional[float]:
    age = last_activity_age(task_id, now=now)
    if age is not None:
        return age
    try:
        mtime = os.path.getmtime(checkpoint_path(task_id))
    except OSError:
        return None
    return max(0.0, time.time() - mtime)

#: 内存保留的最近事件条数（快照里只带尾部摘要）
DEFAULT_TAIL = 40

#: 单条事件文本截断长度（防单条超大 payload 撑爆快照）
_EVENT_TEXT_MAX = 400

_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")


def _checkpoint_dir(base_dir: Optional[str] = None) -> str:
    if base_dir:
        return base_dir
    env_dir = os.environ.get("GRAPE_CHECKPOINT_DIR", "")
    if env_dir:
        return env_dir
    return os.path.join(os.path.expanduser("~"), ".cache", "grape-task-checkpoints")


def checkpoint_path(task_id: str, base_dir: Optional[str] = None) -> str:
    tid = _SAFE_ID.sub("_", str(task_id or "task"))[:120] or "task"
    return os.path.join(_checkpoint_dir(base_dir), f"{tid}.json")


_PATH_LOCKS: Dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_thread_lock(path: str) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(path)
        if lk is None:
            lk = threading.Lock()
            _PATH_LOCKS[path] = lk
        return lk


class _PathWriteLock:

    def __init__(self, path: str):
        self.path = path
        self._tl = _path_thread_lock(path)
        self._fd: Optional[int] = None

    def __enter__(self) -> "_PathWriteLock":
        self._tl.acquire()
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_EX)
            except Exception as e:
                log.debug(f"checkpoint: flock(LOCK_EX) degraded to lockless: {e}")
        except Exception as e:
            log.debug(f"checkpoint: write lock setup degraded: {e}")
            self._fd = None
        return self

    def __exit__(self, *exc) -> bool:
        try:
            if self._fd is not None:
                try:
                    import fcntl
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                except Exception:
                    pass
                os.close(self._fd)
                self._fd = None
        finally:
            self._tl.release()
        return False


def _read_json_locked(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_locked(path: str, payload: Dict[str, Any]) -> None:
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    with _PathWriteLock(path):
        _write_json_locked(path, payload)


def record_handoff(task_id: str, *, source_task_id: str = "", source_session_id: str = "",
                   reason: str = "", repo_key: str = "", issue_id: str = "",
                   agent_type: str = "", handed_at: Optional[str] = None,
                   base_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = checkpoint_path(task_id, base_dir)
    handoff = {
        "source_task_id": str(source_task_id or task_id or ""),
        "source_session_id": str(source_session_id or ""),
        "reason": str(reason or "requeue")[:200],
        "repo_key": str(repo_key or ""),
        "issue_id": str(issue_id or ""),
        "agent_type": str(agent_type or ""),
        "handed_at": handed_at or datetime.now(timezone.utc).isoformat(),
        "snapshot_path": path,
    }
    try:
        # 读旧快照 → 合并 handoff → 原子替换：整体持锁，避免与旧实例 flush 并发时
        # 丢失对方已写入的字段/交接（Issue #5273 QA 复审）。
        with _PathWriteLock(path):
            payload: Dict[str, Any] = _read_json_locked(path) or {}
            payload.setdefault("task_id", str(task_id or ""))
            payload.setdefault("events", [])
            payload.setdefault("event_count", len(payload.get("events") or []))
            payload["handoff"] = handoff
            payload["updated_at"] = datetime.now(timezone.utc).isoformat()
            _write_json_locked(path, payload)
        return handoff
    except Exception:
        return None


def _load_handoff_at_path(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    handoff = data.get("handoff") if isinstance(data, dict) else None
    return handoff if isinstance(handoff, dict) and handoff else None


def load_handoff(task_id: str, base_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return _load_handoff_at_path(checkpoint_path(task_id, base_dir))


def _clip(data: Any) -> str:
    if isinstance(data, str):
        s = data
    else:
        try:
            s = json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            s = str(data)
    return s[:_EVENT_TEXT_MAX]


class TaskCheckpoint:

    def __init__(self, task_id: str, interval: float = DEFAULT_FLUSH_INTERVAL,
                 tail: int = DEFAULT_TAIL, base_dir: Optional[str] = None,
                 attempt: int = 0):
        self.task_id = str(task_id or "")
        self.attempt = _attempt_of(attempt)
        self.interval = float(interval) if interval and interval > 0 else DEFAULT_FLUSH_INTERVAL
        self.path = checkpoint_path(task_id, base_dir)
        self._events: Deque[Dict[str, Any]] = deque(maxlen=max(1, int(tail)))
        self._event_count = 0
        self._last_flush = 0.0
        # Issue #5165：可续跑工作快照（worktree diff / todo / 最后步骤）提供者。
        # 由调用方注入（知道 cwd 与任务上下文），flush 时尽力采集并入快照。
        self._snapshot_provider = None
        # Issue #5165 复审：executor 在 done 事件里已产出权威 progress_snapshot
        # （含真实 step/tool 计数），调用方 record 后优先使用，避免再采样一次；
        # 读侧（resume_context）与写侧共用同一份快照。
        self._latest_snapshot: Optional[Dict[str, Any]] = None
        # Issue #5273：显式 scratch 交接元数据（接管/重派方在终止旧实例时登记）。
        # 初始化即读取已有文件，避免新实例首次 flush 覆盖掉交接记录。
        self._handoff: Optional[Dict[str, Any]] = load_handoff(self.task_id, base_dir)

    def set_handoff(self, handoff: Optional[Dict[str, Any]]) -> None:
        if isinstance(handoff, dict) and handoff:
            self._handoff = handoff

    @property
    def handoff(self) -> Optional[Dict[str, Any]]:
        return self._handoff

    def refresh_handoff(self) -> Optional[Dict[str, Any]]:
        if not self._handoff:
            self._handoff = _load_handoff_at_path(self.path)
        return self._handoff

    def set_snapshot_provider(self, provider) -> None:
        self._snapshot_provider = provider if callable(provider) else None

    def record_snapshot(self, snapshot: Any) -> None:
        """登记 executor/上层产出的权威工作快照（dict 才生效）。

        executor 快照只含本 attempt 的计数；代次一律归一为本检查点代次，tool 计数
        按该代次登记，回队后的新 attempt 不会读到上一轮的计数。
        """
        if isinstance(snapshot, dict) and snapshot:
            snap = dict(snapshot)
            # 代次以本检查点为准：executor 产出的快照只有本 attempt 的计数，
            # 缺省或外来代次都归一成本实例的代次，回队后的新实例据此隔离。
            snap["attempt"] = self.attempt
            self._latest_snapshot = snap
            if "tool_count" in snap:
                record_tool_progress(
                    self.task_id, snap.get("tool_count") or 0,
                    attempt=self.attempt)

    def recent_events(self) -> List[Dict[str, Any]]:
        return [e for e in list(self._events) if isinstance(e, dict)]

    def recent_text(self) -> str:
        return "\n".join(str(e.get("text") or "") for e in self.recent_events()
                         if e.get("type") == "text")

    def _collect_snapshot(self) -> Optional[Dict[str, Any]]:
        snap: Dict[str, Any] = dict(self._latest_snapshot or {})
        if self._snapshot_provider and not snap.get("worktree_diff_stat"):
            try:
                extra = self._snapshot_provider()
                if isinstance(extra, dict):
                    for k, v in extra.items():
                        snap.setdefault(k, v)
            except Exception as e:
                log.debug(f"checkpoint: snapshot provider skipped: {e}")
        # Issue #5471：快照带上真实执行阶段（最近事件类型），供超时终态归因。
        if not snap.get("phase"):
            _ph = last_activity_phase(self.task_id)
            if _ph:
                snap["phase"] = _ph
        # Issue #6445：快照缺失 tool_count 时从同代次的活跃度登记补齐，续跑时保留
        # 已完成工作。只看本检查点代次的登记——上一轮的落盘快照不是本轮进度。
        if not snap.get("tool_count"):
            _tc = last_tool_count(self.task_id, attempt=self.attempt)
            if _tc:
                snap["tool_count"] = _tc
        if snap:
            snap.setdefault("attempt", self.attempt)
        return snap or None


    def feed(self, evt_type: str, data: Any) -> None:
        self._events.append({"type": str(evt_type or ""), "text": _clip(data)})
        self._event_count += 1
        # Issue #5471：同步登记进程内活跃度与真实执行阶段，供外层看门狗分段等待
        # 判断非静默，并在超时终态透出 phase。
        record_activity(self.task_id, phase=str(evt_type or ""))
        if time.monotonic() - self._last_flush >= self.interval:
            self.flush()

    def flush(self) -> bool:
        self._last_flush = time.monotonic()
        try:
            payload = {
                "task_id": self.task_id,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "event_count": self._event_count,
                "events": list(self._events),
            }
            _snap = self._collect_snapshot()
            if _snap:
                payload["progress_snapshot"] = _snap
            # Issue #5273：旧实例在被终止前构造的 TaskCheckpoint 内存里没有 handoff；
            # 它随后的 flush 不能重建 payload 抹掉 terminate 已落盘的交接 → 磁盘有则继承。
            # QA 复审：读取旧快照与写回必须同锁完成，否则读/写之间 record_handoff 落盘的
            # 交接仍会被无 handoff 的 payload 覆盖。
            with _PathWriteLock(self.path):
                _handoff = self._handoff
                if not _handoff:
                    _existing = _read_json_locked(self.path)
                    if isinstance(_existing, dict):
                        _cand = _existing.get("handoff")
                        if isinstance(_cand, dict) and _cand:
                            _handoff = _cand
                            self._handoff = _cand
                if _handoff:
                    payload["handoff"] = _handoff
                _write_json_locked(self.path, payload)
            return True
        except Exception:
            return False

    def clear(self) -> None:
        clear_activity(self.task_id)
        with _PathWriteLock(self.path):
            _snap = _read_json_locked(self.path)
            if isinstance(_snap, dict):
                _cand = _snap.get("handoff")
                if isinstance(_cand, dict) and _cand:
                    return
            for p in (self.path, self.path + ".tmp"):
                try:
                    os.remove(p)
                except OSError as e:
                    log.debug(f"checkpoint: clear() skipped {p}: {e}")


    def load(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if not isinstance(data, dict) or "events" not in data:
            return None
        return data

    def resume_context(self, snap: Optional[Dict[str, Any]] = None) -> str:
        data = snap if snap is not None else self.load()
        if not data:
            return ""
        events: List[Dict[str, Any]] = [e for e in (data.get("events") or [])
                                        if isinstance(e, dict)]
        lines = []
        for i, e in enumerate(events, 1):
            lines.append(f"{i}. [{e.get('type') or 'event'}] {e.get('text') or ''}")
        tail_txt = "\n".join(lines)
        # Issue #5165 AC5：续跑上下文必须带上工作快照（worktree diff / todo / 最后步骤），
        # 否则仅回放事件文本、上一轮已完成的文件改动与待办会丢失。
        snap_txt = ""
        try:
            from src.domains.runtime.engine.timeout_policy import (
                render_progress_snapshot_text)
            snap_txt = render_progress_snapshot_text(data.get("progress_snapshot"))
        except Exception:
            snap_txt = ""
        _snap_block = f"\n{snap_txt}\n" if snap_txt else ""
        # Issue #5273：显式 scratch 交接块——告知新实例旧实例已被接管/重派终止，
        # 快照路径与交接来源可复盘，必须显式读取而非假定旧实现仍在 worktree。
        _handoff_block = ""
        _hb = data.get("handoff")
        if isinstance(_hb, dict) and _hb:
            _handoff_block = (
                "\n\n[grape runtime] NOTE: this task was explicitly handed over from a "
                "previous instance (source_task="
                f"{_hb.get('source_task_id') or '?'}, source_session="
                f"{_hb.get('source_session_id') or 'none'}, reason="
                f"{_hb.get('reason') or 'requeue'}, handed_at={_hb.get('handed_at') or '?'}). "
                "The scratch snapshot is preserved and must be read explicitly "
                f"(path: {_hb.get('snapshot_path') or self.path}, env GRAPE_RESUME_CHECKPOINT); "
                "do not assume the previous implementation is still in the worktree."
            )
        _why = ("a previous instance was terminated and this task was requeued"
                if _handoff_block else "a previous attempt of this task timed out and was auto-retried")
        return (
            _handoff_block
            + f"\n\n[grape runtime] NOTE: {_why}. "
            f"Progress snapshot ({data.get('event_count', len(events))} events so far, "
            f"latest {len(events)} shown, newest last, saved at {data.get('updated_at', '?')}):"
            f"{_snap_block}\n"
            f"{tail_txt}\n"
            "Continue from this progress instead of redoing completed steps where practical."
        )


def inject_resume(task: Dict[str, Any], env: Dict[str, str], prompt: str,
                  ckpt: "TaskCheckpoint") -> Tuple[str, bool]:
        # Issue #5273：显式 scratch 交接优先于「同 worker 重试」判据——
        # 接管/重派路径不经过 _grape_resume_attempt，仍必须显式读取旧实例快照。
    try:
        handoff = ckpt.handoff or ckpt.refresh_handoff()
        if int(task.get("_grape_resume_attempt") or 0) < 2 and not handoff:
            return prompt, False
        snap = ckpt.load()
        if not snap:
            return prompt, False
        ctx = ckpt.resume_context(snap)
        if not ctx:
            return prompt, False
        env.setdefault("GRAPE_RESUME_CHECKPOINT", ckpt.path)
        return prompt + ctx, True
    except Exception:
        return prompt, False
