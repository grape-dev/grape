"""运行日志实时推送：task_id → asyncio.Queue 订阅表（SSE fanout）。

设计（对齐 multica TaskMessage 广播模型，grape 用 SSE 而非 WS）：
- 服务端进程内维护 task_id → set[asyncio.Queue] 订阅表
- worker 上报消息落库后 fanout 到订阅队列（队列满丢弃保活，SSE 重连靠 ?since= 补数据）
- SSE 端点（src/domains/runtime/routes/task_logs.py）先发存量、再阻塞读队列
- DB 是唯一事实源，实时推送只是加速；断线/新开页用 GET /messages?since= 增量回源
"""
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
    """同步 fanout（report_messages 落库后调用，任意线程安全）。

    put 走订阅者 loop 的 call_soon_threadsafe——fanout 可能从 ingestion 循环
    （uvicorn loop）或同步兜底路径（任意线程）被调用，跨线程 put 必须线程安全。
    队列满丢弃最旧一条再放（实时通道允许丢，历史靠 DB + since 回源）。
    """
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
    """Issue #887：技能来源标注消息（worker/服务端执行前上报）。

    统一格式「skill 来源：绑定=X / 实际=Y」——worker 通过 report_messages 上报后
    落 task_messages / events.agent_logs（详情页「处理记录」）并 fanout 到 SSE。
    data.skill_source 结构化字段由 _to_payload 透传给前端（issue #887 可观测）。

    Issue #1635：``source_info``（skill_id/scope/type/version/digest）与 ``drift``
    一并写入 skill_source 并在来源行展示，供溯源与漂移可见。
    """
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
    """worker 消息 {type, data, seq?} → 前端 SSE payload。

    seq 由 report_messages 落库后传入（DB 权威 MAX+1），透传给前端做断线重连
    去重（events.js: evt.seq <= _taskLog.seq 跳过）。兼容旧调用：无 seq 字段则不带。
    返回 None 表示无需推送（done 等终态事件由事件轮询兜底）。
    created_at 取服务端接收时刻（UTC ISO）：worker 消息不带时间戳，落库与 fanout
    同在 report_messages 内执行，与 task_messages.created_at 同源（时间本地化见
    docs/event-time-localization-design.md）。
    """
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
        # Issue #3819：tool_use / tool_finish 透传 tool_call_id（缺失为空串），
        # 前端/日志可按 id join 同一次工具调用。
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
