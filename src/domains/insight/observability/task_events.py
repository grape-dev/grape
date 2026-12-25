"""AG-UI 实时事件流：task_messages → AG-UI 1.0 事件适配（设计文档 §5）。

授权语义（现在声明，路由层执行）：SSE 建立前按任务详情页同一权限模型校验
task 归属/可见性，越权 404——事件流内容等价于 task_messages 读取权限，
不允许任意 task_id 订阅。

事件映射（task_messages.type → AG-UI 事件族）：
  会话开始            → RUN_STARTED
  step_start          → STEP_STARTED（1.0 lifecycle）
  step_finish         → STEP_FINISHED
  tool_use            → TOOL_CALL_START / TOOL_CALL_ARGS / TOOL_CALL_END
  text                → TEXT_MESSAGE_START / CONTENT / END
  reasoning           → RAW（AG-UI 1.0 无 reasoning 事件族的透传约定）
  error               → RAW（错误事件透传）
  done / 会话结束      → RUN_FINISHED

实现约定：
- 从上次 seq 之后增量拉取（客户端断线重连带 last_event_id=seq）
- 官方 Python SDK（ag-ui-protocol）生成事件对象，EventEncoder 编码 SSE 帧
- 任务已终态且消息发完 → 发 RUN_FINISHED 后正常关流（不是无限挂住）
- 传递方式：同源 cookie（EventSource 原生携带，无 token 入 URL 落日志）
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Optional

try:  # 依赖已声明（requirements.txt ag-ui-protocol），但精简
    # 部署缺装时模块仍可导入（路由注册不受影响），端点在路由层结构化 501 降级。
    from ag_ui.core import (
        PROTOCOL_VERSION,
        RunFinishedEvent,
        RunStartedEvent,
        RawEvent,
        StepFinishedEvent,
        StepStartedEvent,
        TextMessageContentEvent,
        TextMessageEndEvent,
        TextMessageStartEvent,
        ToolCallArgsEvent,
        ToolCallEndEvent,
        ToolCallStartEvent,
    )
    from ag_ui.encoder import EventEncoder

    _AG_UI_AVAILABLE = True
except ImportError:  # pragma: no cover - 缺依赖环境
    _AG_UI_AVAILABLE = False

from src.kernel.config import log


def ag_ui_available() -> bool:
    """ag-ui-protocol 是否可用（路由层据此 501 降级）。"""
    return _AG_UI_AVAILABLE

# B2 数值来源与 rationale（详见设计文档 §5）：
# POLL_SECONDS=2.0：事件到达延迟与 DB 轮询成本的平衡点——task_messages 由 runtime
# 写路径毫秒级落库，2s 轮询已满足 AG-UI 流式观感；单流 DB 读上界 = 30 次/分钟 ×
# MAX_STREAM_MINUTES（120min 硬上限）≈ 3600 次，成本可控。IDLE_CLOSE/MAX_STREAM
# 数值口径见设计文档 §5。均为 v1 运营默认，可按实测调。
POLL_SECONDS = 2.0
IDLE_CLOSE_MINUTES = 15          # 无新消息且任务非运行态 → 关流
MAX_STREAM_MINUTES = 120         # 硬上限，防挂死


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _task_messages_after(task_id: str, after_seq: int, limit: int = 500) -> List[Dict[str, Any]]:
    """增量拉取 task_messages（runtime 域原语转发，seq 升序）。"""
    from src.domains.runtime import public as runtime_public
    try:
        rows = runtime_public.trace_task_steps(task_id, limit, after_seq)
    except Exception as e:
        log.warning(f"obs task events fetch failed task={task_id}: {e}")
        return []
    out = []
    for r in rows or []:
        try:
            seq = int(r.get("seq") or 0)
        except Exception as _ne:  # noqa: BLE001 - 坏 seq 行跳过（解析防御，留痕）
            log.debug(f"obs task events: skip bad seq row task={task_id}: {_ne}")
            continue
        if seq > after_seq:
            out.append(r)
    out.sort(key=lambda r: int(r.get("seq") or 0))
    return out


class TaskEventsStoreUnavailable(Exception):
    pass


def _task_row(task_id: str) -> Optional[Dict[str, Any]]:
    """任务行（归属/状态），runtime 域。"""
    from src.domains.runtime import public as runtime_public
    try:
        rows = runtime_public.trace_tasks_for_task(task_id)
    except Exception as e:
        log.warning(f"obs task row lookup failed task={task_id}: {e}")
        raise TaskEventsStoreUnavailable(task_id) from e
    for r in rows or []:
        if str(r.get("id") or "") == str(task_id):
            return r
    return None


def assert_task_visible(user: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    """授权语义：任务详情同权。不可见/不存在 → 抛 TaskNotVisible（路由层 404）。"""
    from src.domains.insight.observability.overview import visible_repo_keys
    row = _task_row(task_id)
    if not row:
        raise TaskNotVisible(task_id)
    rk = row.get("repo_key") or ""
    if rk not in set(visible_repo_keys(user)):
        raise TaskNotVisible(task_id)
    return row


class TaskNotVisible(Exception):
    pass


_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "timeout"}


def _msg_to_events(task_id: str, run_id: str, msg: Dict[str, Any]) -> List[Any]:
    """一条 task_messages 行 → 0..n 个 AG-UI 事件。"""
    mtype = str(msg.get("type") or "")
    seq = int(msg.get("seq") or 0)
    ts = _now_ms()
    mid = f"{task_id}:{seq}"

    # AG-UI 1.0 事件无 step_id 字段；step 序号放 stepName 前缀（客户端可解析）
    if mtype == "step_start":
        return [StepStartedEvent(stepName=f"[{seq}] {str(msg.get('content') or '')[:100]}", timestamp=ts)]
    if mtype == "step_finish":
        return [StepFinishedEvent(stepName=str(seq), timestamp=ts)]
    if mtype == "tool_use":
        tool = str(msg.get("tool") or "tool")
        call_id = f"call_{seq}"
        events: List[Any] = [ToolCallStartEvent(toolCallId=call_id, toolCallName=tool, timestamp=ts)]
        args = {}
        raw_input = msg.get("input_json") or ""
        if raw_input:
            try:
                args = json.loads(raw_input)
            except Exception:
                args = {"_raw": str(raw_input)[:2048]}
        events.append(ToolCallArgsEvent(toolCallId=call_id, delta=json.dumps(args, ensure_ascii=False), timestamp=ts))
        events.append(ToolCallEndEvent(toolCallId=call_id, timestamp=ts))
        return events
    if mtype == "text":
        content = str(msg.get("content") or "")
        events = [TextMessageStartEvent(messageId=mid, role="assistant", timestamp=ts)]
        if content:
            events.append(TextMessageContentEvent(messageId=mid, delta=content, timestamp=ts))
        events.append(TextMessageEndEvent(messageId=mid, timestamp=ts))
        return events
    if mtype in ("reasoning", "error", "done"):
        payload = {"kind": mtype, "task_id": task_id, "seq": seq,
                   "content": str(msg.get("content") or msg.get("output") or "")[:8192]}
        return [RawEvent(event=payload, source="task_messages", timestamp=ts)]
    return []


async def stream_task_events(user: Dict[str, Any], task_id: str,
                             last_event_id: str = "") -> AsyncGenerator[str, None]:
    """SSE 生成器：AG-UI 事件帧（EventEncoder 编码）。

    last_event_id：客户端断线重连时传上一个 seq，从其后继续。
    """
    task_row = assert_task_visible(user, task_id)
    encoder = EventEncoder(accept="text/event-stream")
    run_id = task_id

    try:
        after_seq = int(str(last_event_id or "").strip() or 0)
    except ValueError:
        after_seq = 0

    yield encoder.encode(RunStartedEvent(
        threadId=task_id, runId=run_id, protocolVersion=PROTOCOL_VERSION, timestamp=_now_ms()))

    import time
    started = time.monotonic()
    idle_since = time.monotonic()
    last_seq_sent = after_seq
    finished = False

    while not finished:
        # CS3-08：时长/空闲上限统一在循环顶部判定——
        # 有消息持续流入时也必须检查，SSE 不得超过 120 分钟硬上限。
        if time.monotonic() - started > MAX_STREAM_MINUTES * 60:
            log.info(f"obs task events: {task_id} hit MAX_STREAM_MINUTES "
                      f"{MAX_STREAM_MINUTES}, closing stream")
            break
        if time.monotonic() - idle_since > IDLE_CLOSE_MINUTES * 60:
            log.info(f"obs task events: {task_id} idle {IDLE_CLOSE_MINUTES}min "
                      f"and not running, closing stream")
            break
        msgs = _task_messages_after(task_id, last_seq_sent)
        if msgs:
            idle_since = time.monotonic()
            for m in msgs:
                for ev in _msg_to_events(task_id, run_id, m):
                    frame = encoder.encode(ev)
                    yield frame
                last_seq_sent = max(last_seq_sent, int(m.get("seq") or 0))
        else:
            try:
                row = _task_row(task_id)
            except TaskEventsStoreUnavailable:
                row = None
            status = str((row or {}).get("status") or "").lower()
            if status in _TERMINAL_STATUSES:
                # 终态且无新消息 → 再确认一轮（收尾消息可能延迟落库）后关流
                await asyncio.sleep(POLL_SECONDS)
                tail = _task_messages_after(task_id, last_seq_sent)
                if tail:
                    for m in tail:
                        for ev in _msg_to_events(task_id, run_id, m):
                            yield encoder.encode(ev)
                        last_seq_sent = max(last_seq_sent, int(m.get("seq") or 0))
                finished = True
                break
        if not finished:
            await asyncio.sleep(POLL_SECONDS)

    status = ""
    try:
        row = _task_row(task_id)
        status = str((row or {}).get("status") or "")
    except Exception as _fe:  # noqa: BLE001 - 收尾状态读取尽力而为（留痕）
        log.debug(f"obs task events: final status read failed task={task_id}: {_fe}")
    yield encoder.encode(RunFinishedEvent(threadId=task_id, runId=run_id,
                                          timestamp=_now_ms()))
