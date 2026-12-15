import asyncio
import json
from collections import defaultdict

from src.kernel.config import log

_subscribers: dict[str, set[tuple[asyncio.Queue, asyncio.AbstractEventLoop]]] = defaultdict(set)
_lock = asyncio.Lock()

# 单队列容量：消息量极大时丢弃最旧（实时性优先，补数据靠 since 回源）
_QUEUE_MAX = 500


async def subscribe(task_id: str) -> asyncio.Queue:
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAX)
    async with _lock:
        _subscribers[task_id].add((q, loop))
    return q


async def unsubscribe(task_id: str, q: asyncio.Queue):
    async with _lock:
        s = _subscribers.get(task_id)
        if s:
            s.discard(next((t for t in s if t[0] is q), None))
            if not s:
                _subscribers.pop(task_id, None)


def fanout(task_id: str, messages: list):
    s = _subscribers.get(task_id)
    if not s:
        return
    for m in messages:
        if not isinstance(m, dict):
            continue
        payload = _to_payload(m)
        if payload is None:
            continue
        for q, loop in list(s):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            if loop.is_running():
                loop.call_soon_threadsafe(q.put_nowait, payload)
            else:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass


def build_skill_source_message(bound: str, actual: str, source: str,
                               ok: bool = True, reason: str = "",
                               source_info: dict | None = None,
                               drift: dict | None = None) -> dict:
    skill_source = {"bound": bound or "", "actual": actual or "",
                    "source": source or "", "ok": bool(ok)}
    if reason:
        skill_source["reason"] = str(reason)[:300]
    _extra_line = ""
    if isinstance(source_info, dict):
        for _k in ("skill_id", "scope", "type", "version", "digest"):
            if _k in source_info and source_info[_k] not in (None, ""):
                skill_source[_k] = source_info[_k]
                _extra_line += f" {_k}={source_info[_k]}"
    if isinstance(drift, dict):
        skill_source["drift"] = drift
        _ver = drift.get("version") or {}
        _extra_line += (f" drift_extra={len(drift.get('extra') or [])}"
                        f" drift_missing={len(drift.get('missing') or [])}"
                        f" drift_kind={_ver.get('kind') or 'none'}")
    line = (f"[skill] source: bound={bound or '-'} actual={actual or '-'} "
            f"source={source or '-'} ok={int(bool(ok))}"
            + (f" reason={str(reason)[:300]}" if reason else "")
            + _extra_line)
    return {"type": "log", "data": {"text": line, "skill_source": skill_source}}


def _to_payload(m: dict) -> dict | None:
    t = m.get("type", "log")
    if t == "done":
        return None
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    d = m.get("data")
    payload: dict = {"type": t}
    seq = m.get("seq")
    if isinstance(seq, int):
        payload["seq"] = seq
    if isinstance(d, dict):
        tool = str(d.get("tool") or "")
        tool_call_id = str(d.get("tool_call_id") or "")
        if t == "tool_use":
            try:
                inp = json.loads(d.get("input") or "{}") if isinstance(d.get("input"), str) else (d.get("input") or {})
            except Exception:
                inp = {}
            payload.update({"tool": tool, "content": "", "input": inp, "output": "",
                            "tool_call_id": tool_call_id, "created_at": _now})
            return payload
        content = str(d.get("text") or d.get("content") or "")
        payload.update({"tool": tool, "content": content, "input": {}, "output": "",
                        "tool_call_id": tool_call_id, "created_at": _now})
        # Issue #887：技能来源标注字段透传（绑定值 vs 实际值）
        _ss = d.get("skill_source")
        if isinstance(_ss, dict):
            payload["skill_source"] = _ss
        return payload
    payload.update({"tool": "", "content": str(d or ""), "input": {}, "output": "", "created_at": _now})
    return payload


def sse_frame(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
