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
import os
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

POLL_SECONDS_ENV = "GRAPE_OBS_TASK_EVENTS_POLL_SECONDS"
IDLE_CLOSE_MINUTES_ENV = "GRAPE_OBS_TASK_EVENTS_IDLE_CLOSE_MINUTES"
MAX_STREAM_MINUTES_ENV = "GRAPE_OBS_TASK_EVENTS_MAX_STREAM_MINUTES"
FETCH_LIMIT_ENV = "GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT"
STEP_TEXT_MAX_ENV = "GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS"
TOOL_RAW_MAX_ENV = "GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS"
RAW_CONTENT_MAX_ENV = "GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS"


class TaskEventsConfigError(Exception):
    """SSE 流控参数未配置或非法（缺省时端点显式禁用，不使用隐藏默认值）。"""


_UNSET = object()


class StreamConfig:
    def __init__(self, poll_seconds: float, idle_close_minutes: float,
                 max_stream_minutes: float, *, fetch_limit=None,
                 step_text_max=None, tool_raw_max=None, raw_content_max=None):
        self.poll_seconds = poll_seconds
        self.idle_close_minutes = idle_close_minutes
        self.max_stream_minutes = max_stream_minutes
        self.fetch_limit = fetch_limit
        self.step_text_max = step_text_max
        self.tool_raw_max = tool_raw_max
        self.raw_content_max = raw_content_max


def _positive_env(name: str, parser):
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = parser(raw)
    except (TypeError, ValueError):
        raise TaskEventsConfigError(f"{name} must be a positive number")
    if value <= 0:
        raise TaskEventsConfigError(f"{name} must be a positive number")
    return value


def _optional_positive_int_env(name: str) -> Optional[int]:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise TaskEventsConfigError(f"{name} must be a positive integer")
    if value <= 0:
        raise TaskEventsConfigError(f"{name} must be a positive integer")
    return value


def _truncate_env(value: str, name: str, limit=_UNSET) -> str:
    if limit is _UNSET:
        limit = _optional_positive_int_env(name)
    if limit is None:
        return value
    return value[:limit]


def load_stream_config() -> StreamConfig:
    poll = _positive_env(POLL_SECONDS_ENV, float)
    idle = _positive_env(IDLE_CLOSE_MINUTES_ENV, float)
    max_stream = _positive_env(MAX_STREAM_MINUTES_ENV, float)
    missing = [name for name, value in (
        (POLL_SECONDS_ENV, poll),
        (IDLE_CLOSE_MINUTES_ENV, idle),
        (MAX_STREAM_MINUTES_ENV, max_stream),
    ) if value is None]
    if missing:
        raise TaskEventsConfigError(
            "task event stream disabled: missing configuration "
            + ", ".join(missing))
    limits = {
        name: _optional_positive_int_env(name)
        for name in (FETCH_LIMIT_ENV, STEP_TEXT_MAX_ENV,
                     TOOL_RAW_MAX_ENV, RAW_CONTENT_MAX_ENV)
    }
    return StreamConfig(
        poll, idle, max_stream,
        fetch_limit=limits[FETCH_LIMIT_ENV],
        step_text_max=limits[STEP_TEXT_MAX_ENV],
        tool_raw_max=limits[TOOL_RAW_MAX_ENV],
        raw_content_max=limits[RAW_CONTENT_MAX_ENV],
    )


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _task_messages_after(task_id: str, after_seq: int,
                         limit: Optional[int] = _UNSET) -> List[Dict[str, Any]]:
    """增量拉取 task_messages（runtime 域原语转发；seq>after_seq 由 SQL 保证升序）。"""
    from src.domains.runtime import public as runtime_public
    if limit is _UNSET:
        limit = _optional_positive_int_env(FETCH_LIMIT_ENV)
    try:
        rows = runtime_public.trace_task_steps(task_id, limit, after_seq)
    except Exception as e:
        log.warning(f"obs task events fetch failed task={task_id}: {e}")
        raise TaskEventsStoreUnavailable(task_id) from e
    return list(rows or [])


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
    """授权语义：复用 runtime 统一任务访问判定（任务详情同权）。

    不可见/不存在 → TaskNotVisible（路由层 404）；API Key 仓库范围等 403
    由 runtime 既有 check_repo_access 原样透出；存储故障保持 500 语义。
    """
    from fastapi import HTTPException
    from src.domains.runtime import public as runtime_public
    row = _task_row(task_id)
    if not row:
        raise TaskNotVisible(task_id)
    try:
        runtime_public.ensure_task_user_access(task_id, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise TaskNotVisible(task_id)
        raise
    return row


class TaskNotVisible(Exception):
    pass


_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "timeout"}


def _msg_to_events(task_id: str, msg: Dict[str, Any], *,
                   step_text_max=_UNSET, tool_raw_max=_UNSET,
                   raw_content_max=_UNSET) -> List[Any]:
    """一条 task_messages 行 → 0..n 个 AG-UI 事件。"""
    mtype = str(msg.get("type") or "")
    seq = int(msg.get("seq") or 0)
    ts = _now_ms()
    mid = f"{task_id}:{seq}"

    if mtype == "step_start":
        display = _truncate_env(str(msg.get("content") or ""),
                                STEP_TEXT_MAX_ENV, step_text_max)
        return [StepStartedEvent(stepName=str(seq),
                                 metadata={"display": display}, timestamp=ts)]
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
                args = {"_raw": _truncate_env(str(raw_input), TOOL_RAW_MAX_ENV,
                                              tool_raw_max)}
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
        content = _truncate_env(
            str(msg.get("content") or msg.get("output") or ""),
            RAW_CONTENT_MAX_ENV, raw_content_max)
        payload = {"kind": mtype, "task_id": task_id, "seq": seq,
                   "content": content}
        return [RawEvent(event=payload, source="task_messages", timestamp=ts)]
    return []


async def stream_task_events(user: Dict[str, Any], task_id: str,
                             last_event_id: str = "") -> AsyncGenerator[str, None]:
    """SSE 生成器：AG-UI 事件帧（EventEncoder 编码）。

    last_event_id：客户端断线重连时传上一个 seq，从其后继续。
    """
    assert_task_visible(user, task_id)
    cfg = load_stream_config()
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
    store_failed = False
    idle_logged = False

    while not finished:
        if time.monotonic() - started > cfg.max_stream_minutes * 60:
            log.info(f"obs task events: {task_id} hit {MAX_STREAM_MINUTES_ENV} "
                      f"{cfg.max_stream_minutes}, closing stream")
            break
        try:
            msgs = _task_messages_after(task_id, last_seq_sent, cfg.fetch_limit)
        except TaskEventsStoreUnavailable as e:
            log.warning(f"obs task events: {task_id} message fetch unavailable, "
                        f"closing stream without RUN_FINISHED: {e}")
            store_failed = True
            break
        if msgs:
            idle_since = time.monotonic()
            idle_logged = False
            for m in msgs:
                for ev in _msg_to_events(
                        task_id, m, step_text_max=cfg.step_text_max,
                        tool_raw_max=cfg.tool_raw_max,
                        raw_content_max=cfg.raw_content_max):
                    frame = encoder.encode(ev)
                    yield frame
                last_seq_sent = max(last_seq_sent, int(m.get("seq") or 0))
        else:
            try:
                row = _task_row(task_id)
            except TaskEventsStoreUnavailable as e:
                log.warning(f"obs task events: {task_id} task status unavailable, "
                            f"closing stream without RUN_FINISHED: {e}")
                store_failed = True
                break
            status = str((row or {}).get("status") or "").lower()
            if status in _TERMINAL_STATUSES:
                await asyncio.sleep(cfg.poll_seconds)
                try:
                    tail = _task_messages_after(task_id, last_seq_sent,
                                                 cfg.fetch_limit)
                except TaskEventsStoreUnavailable as e:
                    log.warning(f"obs task events: {task_id} tail fetch unavailable, "
                                f"closing stream without RUN_FINISHED: {e}")
                    store_failed = True
                    break
                if tail:
                    for m in tail:
                        for ev in _msg_to_events(
                                task_id, m, step_text_max=cfg.step_text_max,
                                tool_raw_max=cfg.tool_raw_max,
                                raw_content_max=cfg.raw_content_max):
                            yield encoder.encode(ev)
                        last_seq_sent = max(last_seq_sent, int(m.get("seq") or 0))
                finished = True
                break
            if time.monotonic() - idle_since > cfg.idle_close_minutes * 60:
                if not idle_logged:
                    log.info(f"obs task events: {task_id} idle {cfg.idle_close_minutes}min "
                              f"but task still running (status={status or 'unknown'}), "
                              f"keep waiting")
                    idle_logged = True
        if not finished:
            await asyncio.sleep(cfg.poll_seconds)

    if not store_failed:
        status = ""
        try:
            row = _task_row(task_id)
            status = str((row or {}).get("status") or "")
        except TaskEventsStoreUnavailable as e:
            log.warning(f"obs task events: {task_id} final status unavailable, "
                        f"skipping RUN_FINISHED: {e}")
            store_failed = True
        except Exception as _fe:  # noqa: BLE001 - 收尾状态读取尽力而为（留痕）
            log.debug(f"obs task events: final status read failed task={task_id}: {_fe}")
        if not store_failed:
            yield encoder.encode(RunFinishedEvent(threadId=task_id, runId=run_id,
                                                  timestamp=_now_ms()))
