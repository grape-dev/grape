"""Issue #516 M2：任务进度快照（checkpoint）落盘 / 恢复。

目的：长任务被超时杀死前，把执行进度（最近流式事件摘要）周期性原子落盘；
自动重试时加载快照注入续跑上下文，避免上一轮（最长 1-2 小时）工作全部作废。

设计要点（docs/issue-516/plan.md）：
- **原子写**：先写 `<path>.tmp` 再 `os.replace` rename——进程被杀（超时 kill）时
  文件要么是上一版完整快照、要么不存在，不会出现半截损坏文件被当成有效快照。
- **降级从零跑**：加载失败（损坏/缺字段）返回 None，调用方视为无快照。
- **生命周期**：成功/异常退出路径由 `TaskResourceStack.dispose()` 统一清理；
  超时取消路径（CancelledError 不走 dispose）保留文件供重试续跑。
- **轻量**：内存只留最近 `tail` 条事件摘要（每条文本截断），落盘间隔默认 60s，
  对流式主链路无感知（feed 是纯内存 append + 到点同步小文件写）。
"""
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
_ACTIVITY_LOCK = threading.Lock()


def record_activity(task_id: str, ts: Optional[float] = None,
                    phase: Optional[str] = None) -> None:
    """登记任务一次进度活动（流式事件/心跳），供看门狗判定非静默。"""
    tid = str(task_id or "")
    if not tid:
        return
    with _ACTIVITY_LOCK:
        _ACTIVITY_TS[tid] = time.monotonic() if ts is None else float(ts)
        if phase:
            _ACTIVITY_PHASE[tid] = str(phase)


def last_activity_phase(task_id: str) -> str:
    """任务最近一次进度事件的执行阶段；从未登记 → 空串。"""
    tid = str(task_id or "")
    if not tid:
        return ""
    with _ACTIVITY_LOCK:
        return str(_ACTIVITY_PHASE.get(tid) or "")


def last_activity_age(task_id: str, now: Optional[float] = None) -> Optional[float]:
    """距最近一次进度活动的秒数；从未登记 → None。"""
    tid = str(task_id or "")
    if not tid:
        return None
    with _ACTIVITY_LOCK:
        ts = _ACTIVITY_TS.get(tid)
    if ts is None:
        return None
    cur = time.monotonic() if now is None else float(now)
    return max(0.0, cur - ts)


def clear_activity(task_id: str) -> None:
    """清理任务活跃度登记（成功终态 / 换代次时调用，避免陈旧值误判进度）。"""
    tid = str(task_id or "")
    if not tid:
        return
    with _ACTIVITY_LOCK:
        _ACTIVITY_TS.pop(tid, None)
        _ACTIVITY_PHASE.pop(tid, None)


def checkpoint_progress_phase(task_id: str) -> str:
    """任务超时时可透出的真实执行阶段（最近事件类型）；无登记回退 ``execution``。"""
    return last_activity_phase(task_id) or "execution"


def checkpoint_progress_age(task_id: str, now: Optional[float] = None) -> Optional[float]:
    """任务进度新鲜度（秒）：优先进程内活动登记，回退快照文件 mtime。

    返回 None 表示从未观测到任何进度（看门狗按任务启动时刻起算静默）。
    文件 mtime 是新进程/跨进程场景的兜底，旧快照年龄很大自然视为无进度。
    """
    age = last_activity_age(task_id, now=now)
    if age is not None:
        return age
    try:
        mtime = os.path.getmtime(checkpoint_path(task_id))
    except OSError:
        return None
    # 文件 mtime 是 wall-clock，必须用 time.time() 对齐（不能用调用方传入的 monotonic）。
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
    """快照文件路径：`<dir>/<sanitized task_id>.json`。"""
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
    """序列化同一快照路径的读-改-写（进程内线程锁 + 跨进程文件锁）。

    Issue #5273 QA 复审：旧实例 ``flush`` 与 terminate 的 ``record_handoff`` 并发写同一
    快照时，固定的 ``<path>.tmp`` 会互相覆盖/半截写，且 ``record_handoff`` 的读→写会丢失
    并发交接。这里用唯一 tmp 名 + ``flock`` 把「读旧快照 → 合并 handoff → 原子替换」
    整体串行化，跨进程（旧 worker 与 sweeper/终止方）同样生效。
    """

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
    """锁内读快照原始 JSON（不存在/损坏 → None）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_locked(path: str, payload: Dict[str, Any]) -> None:
    """唯一 tmp 名 + fsync + os.replace 原子写（调用方须已持有 ``_PathWriteLock``）。"""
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
    """tmp + os.replace 原子写（Issue #5273 抽取，record_handoff / flush 共用）。"""
    with _PathWriteLock(path):
        _write_json_locked(path, payload)


def record_handoff(task_id: str, *, source_task_id: str = "", source_session_id: str = "",
                   reason: str = "", repo_key: str = "", issue_id: str = "",
                   agent_type: str = "", handed_at: Optional[str] = None,
                   base_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Issue #5273：把 scratch 交接元数据显式写入 checkpoint 快照（原子写）。

    背景：checkpoint 续跑原本只在「同 worker 超时重试」路径触发（``_grape_resume_attempt``），
    跨实例重派/接管时旧实例草稿不被显式读取。接管/重派方在终止旧实例时调用本函数登记
    交接来源，新实例通过 ``load_handoff`` / ``inject_resume`` 显式读取。

    与「被动捡取」不同：快照不存在时新建最小快照（``events=[]``），保证交接元数据
    不因旧实例来不及落盘而丢失。返回交接 dict；任何失败返回 None（不阻断重派主路径）。
    """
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
    """Issue #5273：显式读取 scratch 交接元数据（无/损坏 → None，不猜测）。"""
    return _load_handoff_at_path(checkpoint_path(task_id, base_dir))


def _clip(data: Any) -> str:
    """事件 payload → 截断文本（dict 尽力 json 序列化，失败退 str）。"""
    if isinstance(data, str):
        s = data
    else:
        try:
            s = json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            s = str(data)
    return s[:_EVENT_TEXT_MAX]


class TaskCheckpoint:
    """单任务进度快照：feed 进度事件 → 周期原子落盘 → 重试加载。"""

    def __init__(self, task_id: str, interval: float = DEFAULT_FLUSH_INTERVAL,
                 tail: int = DEFAULT_TAIL, base_dir: Optional[str] = None):
        self.task_id = str(task_id or "")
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
        """登记 scratch 交接元数据（dict 才生效）；随下一次 flush 原子落盘。"""
        if isinstance(handoff, dict) and handoff:
            self._handoff = handoff

    @property
    def handoff(self) -> Optional[Dict[str, Any]]:
        """当前实例已加载的交接元数据（按构造时的 base_dir 读取，供 inject_resume 复用）。"""
        return self._handoff

    def refresh_handoff(self) -> Optional[Dict[str, Any]]:
        """按实例自身快照路径重读交接（外部在本实例构造之后才登记 handoff 时使用）。"""
        if not self._handoff:
            self._handoff = _load_handoff_at_path(self.path)
        return self._handoff

    def set_snapshot_provider(self, provider) -> None:
        """注入工作快照采集函数（无参 → dict）；best-effort，异常忽略。"""
        self._snapshot_provider = provider if callable(provider) else None

    def record_snapshot(self, snapshot: Any) -> None:
        """登记 executor/上层产出的权威工作快照（dict 才生效）。"""
        if isinstance(snapshot, dict) and snapshot:
            self._latest_snapshot = snapshot

    def recent_events(self) -> List[Dict[str, Any]]:
        """公共访问器：最近事件副本（供 provider/上层读取，避免耦合 ``_events``）。"""
        return [e for e in list(self._events) if isinstance(e, dict)]

    def recent_text(self) -> str:
        """公共访问器：最近 text 事件拼接（供快照 last_step/todo 提取）。"""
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
        return snap or None

    # ---- 写侧 ----

    def feed(self, evt_type: str, data: Any) -> None:
        """喂一条流式事件（内存 append；到落盘间隔则同步 flush）。"""
        self._events.append({"type": str(evt_type or ""), "text": _clip(data)})
        self._event_count += 1
        # Issue #5471：同步登记进程内活跃度与真实执行阶段，供外层看门狗分段等待
        # 判断非静默，并在超时终态透出 phase。
        record_activity(self.task_id, phase=str(evt_type or ""))
        if time.monotonic() - self._last_flush >= self.interval:
            self.flush()

    def flush(self) -> bool:
        """原子落盘当前快照（temp + rename）。失败静默（快照是尽力而为的优化）。"""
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
        """清理快照文件（任务终态成功后调用；幂等）。

        Issue #5273：文件带显式交接（handoff）时保留——旧实例被重派取代后可能晚到
        ``clear()``，删除会把新实例要读的交接一起抹掉。
        """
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

    # ---- 读侧 ----

    def load(self) -> Optional[Dict[str, Any]]:
        """加载快照；不存在/损坏/缺字段 → None（降级从零跑）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if not isinstance(data, dict) or "events" not in data:
            return None
        return data

    def resume_context(self, snap: Optional[Dict[str, Any]] = None) -> str:
        """把快照格式化为注入 prompt 的续跑上下文块（无快照 → 空串）。"""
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
    """Issue #516 M2：重试续跑注入（_execute_task 调用，便于单测）。

    task 带 `_grape_resume_attempt >= 2`（_wrap 重试轮次打的标记）时：
    加载快照 → prompt 追加续跑上下文 + env 注入 `GRAPE_RESUME_CHECKPOINT`。
    快照损坏/缺失 → 原样返回 prompt（降级从零跑）。返回 (prompt, resumed)。
    """
    try:
        # Issue #5273：显式 scratch 交接优先于「同 worker 重试」判据——
        # 接管/重派路径不经过 _grape_resume_attempt，仍必须显式读取旧实例快照。
        # 复用实例属性（__init__ 已按构造 base_dir 读取），不再用 load_handoff(task_id)
        # 忽略 base_dir 重读默认目录。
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
