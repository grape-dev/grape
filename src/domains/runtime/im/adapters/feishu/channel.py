from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Optional

import websockets
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close as WsCloseFrame
from lark_oapi.ws.pb.pbbp2_pb2 import Frame
from lark_oapi.ws.enum import FrameType, MessageType

from ...channel.channel import (
    CancelContext, Channel, ChannelConfig, ChannelError,
    ChannelRegistrationConflict, ChannelWsClosed, PermanentChannelError,
)
from ...channel.capability import Capability
from ...channel.message import InboundMessage, OutboundMessage, SendResult
from ...channel.types import Type
from ...ws_connection_lost_guard import install as _install_ws_lost_guard
from .inbound import parsed_to_inbound
from .outbound import FeishuSender

log = logging.getLogger(__name__)

# Issue #6203：websockets 15.x 在「握手未完成即断开」时会对未初始化的
# ClientConnection 调 connection_lost 并访问缺失的 recv_messages。守卫幂等，
# 导入即装，覆盖本通道全部 ws_connect 入口（12.x 无该类时静默跳过）。
_install_ws_lost_guard()

PERMANENT_WS_ERROR_CODES = ("10002", "10003", "10014")

# 空闲超时：原设计 5 分钟无用户消息就主动断开换新 URL（"飞书停推事件"检测）。
# 但十几个 app 全量每 5 分钟断一次 = 全天候自造断连窗口，而飞书只在长连接在线时
# 投递事件、断连期间的留在它侧队列里等重连补推（实测补推够晚约 65 分钟才落地）。
# 默认放宽到 30 分钟，且保留 env 覆盖用于回滚。
PING_INTERVAL = 120.0

IDLE_RECONNECT_SECS = float(os.getenv("FEISHU_IDLE_RECONNECT_SECS", "1800"))

REPLY_ON_MENTION_ALL = os.getenv("FEISHU_REPLY_ON_MENTION_ALL", "0").strip() == "1"
# 迟到事件丢弃阈值（秒）：飞书断连期间的群消息会在重连后补推，迟到几十秒正常，
# 迟到几分钟以上的群广播再回一句"收到"就是噪声。0 = 关闭该策略。
LATE_DROP_SECS = float(os.getenv("FEISHU_LATE_DROP_SECS", "300"))

# 飞书 WS 关闭码 3001（registered too many connections）：飞书侧对该 app 的并发
# 长连接注册数已到上限，拒绝本次注册。属可重试但需长退避的并发注册冲突，
# 与普通断连（1006/1001 等）区分归因（Issue #3698）。
WS_CLOSE_REGISTER_CONFLICT = 3001
REGISTER_CONFLICT_CLOSE_CODES = frozenset({WS_CLOSE_REGISTER_CONFLICT})


# WS 关闭码的合法来源类型：websockets 的 ConnectionClosed（含 Error/OK 子类）与 Close 帧。
# 只认这两类对象的 .code —— 任意异常自带的同名 .code（HTTP 状态码、业务错误码）不得被
# 误判为 WS 关闭码（PR #1947 审查意见 Optional：原实现沿 cause 链宽匹配任意 .code int）。
_WS_CLOSE_SOURCES = (ConnectionClosed, WsCloseFrame)


def _ws_close_code(exc: BaseException) -> Optional[int]:
    visited: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        for holder in (getattr(cur, "rcvd", None), getattr(cur, "sent", None), cur):
            if not isinstance(holder, _WS_CLOSE_SOURCES):
                continue
            code = getattr(holder, "code", None)
            if isinstance(code, int):
                return code
        cur = cur.__cause__ or cur.__context__
    return None


def _ws_failure(app_id: str, exc: BaseException) -> ChannelError:
    code = _ws_close_code(exc)
    if code in REGISTER_CONFLICT_CLOSE_CODES:
        return ChannelRegistrationConflict(
            f"feishu ws register conflict: app={app_id} close_code={code} ({exc})")
    if code is None:
        return ChannelError(f"feishu ws failed: app={app_id} ({exc!r})")
    return ChannelWsClosed(
        f"feishu ws failed: app={app_id} ws closed code={code} ({exc!r})",
        close_code=code)


from .wire import (_build_ack_frame, _get_header, _parse_card_action, _parse_event,
                    apply_card_chat_type)  # noqa: E402
from ...seen_store import (  # noqa: E402
    SEEN_FLUSH_INTERVAL_SECS, _cleanup_seen_msg_ids, check_and_mark_seen,
    flush_seen_msg_ids,
)

EndpointFetcher = Callable[[str, str], Awaitable[tuple]]
LeaseChecker = Callable[[], bool]
BotInfoFetcher = Callable[[str, str], Awaitable[tuple]]


def _inbound_lag_secs(create_time: Any) -> float | None:
    try:
        ms = float(str(create_time or "").strip())
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return max(0.0, time.time() - ms / 1000.0)


async def _default_bot_info_fetcher(app_id: str, app_secret: str) -> tuple:
    from ...feishu_async import BotContext, FeishuAsync
    api = FeishuAsync()
    try:
        return await api.get_bot_open_id(BotContext(app_id=app_id, app_secret=app_secret))
    finally:
        try:
            await api.close()
        except Exception as e:   # noqa: BLE001 - 关闭失败只告警，不得吞掉身份解析结果
            log.warning("[feishu:%s] bot-info client close failed: %r", app_id, e)


async def _default_endpoint_fetcher(app_id: str, app_secret: str) -> tuple:
    from ...feishu_async import BotContext, FeishuAsync
    api = FeishuAsync()
    try:
        return await api.get_ws_endpoint(BotContext(app_id=app_id, app_secret=app_secret))
    finally:
        # Issue #3735：关闭失败只 WARNING（带 app_id），不得覆盖 endpoint 返回值/原异常
        # ——收尾动作不能反向影响建连主流程。
        try:
            await api.close()
        except Exception as e:
            log.warning("[feishu:%s] endpoint client close failed: %r", app_id, e)


class FeishuChannel(Channel):

    def __init__(
        self,
        cfg: ChannelConfig,
        sender: FeishuSender,
        *,
        endpoint_fetcher: Optional[EndpointFetcher] = None,
        ws_connect: Optional[Callable] = None,
        lease_checker: Optional[LeaseChecker] = None,
        seen_check: Callable[[str, str], bool] = check_and_mark_seen,
        seen_flush: Callable[[str], int] = flush_seen_msg_ids,
        seen_cleanup: Callable[[str], None] = _cleanup_seen_msg_ids,
        seen_flush_interval: float = SEEN_FLUSH_INTERVAL_SECS,
        bot_info_fetcher: BotInfoFetcher | None = None,
        chat_kind_fetcher: Callable[[str], Any] | None = None,
        max_concurrent: int = 20,
        idle_reconnect_secs: float = IDLE_RECONNECT_SECS,
        ping_interval: float = PING_INTERVAL,
    ) -> None:
        self._cfg = cfg
        self._sender = sender
        self._endpoint = endpoint_fetcher
        self._ws_connect = ws_connect or websockets.connect
        self._lease_checker = lease_checker
        self._seen_check = seen_check
        self._seen_flush = seen_flush
        self._seen_cleanup = seen_cleanup
        self._seen_flush_interval = seen_flush_interval
        self._bot_info_fetcher = bot_info_fetcher
        self._chat_kind_fetcher = chat_kind_fetcher
        # 本 app 的 bot 身份（open_id/user_id）：@ 判定用，建连后解析一次并缓存
        self._bot_open_id = ""
        self._bot_user_id = ""
        self._bot_identity_resolved = False
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._idle_reconnect_secs = idle_reconnect_secs
        self._ping_interval = ping_interval
        self._last_user_message_at = 0.0
        self._handler_tasks: set = set()
        self.messages_handled: list = []

    def type(self) -> Type:
        return Type.FEISHU

    def capabilities(self) -> Capability:
        return self._sender.capabilities()

    async def connect(self, ctx: CancelContext) -> None:
        app_id = str(self._cfg.raw.get("app_id", ""))
        app_secret = str(self._cfg.raw.get("app_secret", ""))
        if self._endpoint is None:
            self._endpoint = _default_endpoint_fetcher

        if not ctx.cancelled and self._lease_checker is not None:
            try:
                if not self._lease_checker():
                    log.info("[feishu:%s] lease lost, graceful handover", app_id)
                    return
            except Exception as e:
                log.warning("[feishu:%s] lease check error: %s", app_id, e)

        try:
            ws_url, err_code = await self._endpoint(app_id, app_secret)
        except ChannelError:
            raise
        except Exception as e:
            # 契约：链路断开/基础设施异常一律归一为 ChannelError，
            # 供 Supervisor 退避重连分类（不让原生网络异常绕过分类）
            raise ChannelError(f"ws endpoint fetch failed: {e!r}") from e
        if not ws_url:
            if str(err_code) in PERMANENT_WS_ERROR_CODES:
                raise PermanentChannelError(
                    f"permanent WS failure: code={err_code}, app disabled")
            raise ChannelError(f"no ws endpoint: code={err_code}")

        _ws_service_id = 0
        try:
            if "fpid=" in ws_url:
                _ws_service_id = int(ws_url.split("fpid=")[1].split("&")[0])
        except Exception:
            pass

        # 协议级 ping 禁用（飞书不回协议级 pong）；保活由应用层 PING 负责
        try:
            async with self._ws_connect(
                ws_url, ping_interval=None, close_timeout=5,
            ) as ws:
                # @ 判定依赖本 app 的 bot open_id；解析失败不阻断收消息（退化为旧口径）
                self._last_user_message_at = time.time()
                await self._resolve_bot_identity(app_id, app_secret)
                log.info("[feishu:%s] ws connected (bot_open_id=%s, idle_threshold=%.0fs)",
                         app_id, self._bot_open_id or "-", self._idle_reconnect_secs)
                ping_task = asyncio.get_running_loop().create_task(
                    self._ping_keepalive(ws, _ws_service_id, ctx, app_id))
                flush_task = asyncio.get_running_loop().create_task(
                    self._flush_seen_periodically(ctx, app_id))
                try:
                    async for raw in ws:
                        if ctx.cancelled:
                            break
                        if not isinstance(raw, bytes):
                            continue
                        try:
                            frame = Frame()
                            frame.ParseFromString(raw)
                            ft = FrameType(frame.method)
                        except Exception:
                            continue

                        if ft == FrameType.CONTROL:
                            self._handle_control(ws, frame)
                            continue
                        if ft != FrameType.DATA:
                            continue

                        type_ = _get_header(frame.headers, "type")
                        if type_ not in (MessageType.EVENT.value, MessageType.CARD.value):
                            continue

                        event_data: dict = {}
                        try:
                            event_data = json.loads(
                                frame.payload.decode("utf-8") if frame.payload else "")
                        except Exception:
                            event_data = {}

                        try:
                            await ws.send(_build_ack_frame(frame))
                        except Exception as e:
                            log.warning("[feishu:%s] send ack failed: %s", app_id, e)

                        if not event_data:
                            continue

                        parsed = _parse_event(event_data)
                        if not parsed:
                            if type_ == MessageType.CARD.value:
                                parsed = _parse_card_action(event_data)
                            if not parsed:
                                continue
                        if parsed.get("_action_token"):
                            parsed = await apply_card_chat_type(parsed, self._chat_kind_fetcher)

                        # @ 判定：群消息只有 mentions 命中本 bot 才算点名；
                        # @所有人 默认不算（FEISHU_REPLY_ON_MENTION_ALL=1 可放开）。
                        is_group = str(parsed.get("chat_type") or "") == "group"
                        parsed["mentioned_bot"] = self._mention_hit(parsed)
                        if not (parsed.get("text") or "").strip() and not parsed["mentioned_bot"]:
                            # 空正文且没 @ 本 bot：解析失败/系统通知，照旧丢。
                            # 反向保留：只 @ 了机器人但没写正文（纯"点名"）要走下去，
                            # 否则连绑定引导卡/帮助都不会回（修复前的漏判）。
                            continue
                        lag = _inbound_lag_secs(parsed.get("create_time"))
                        log.info(
                            "[feishu:%s] inbound chat=%s type=%s sender=%s msg=%s "
                            "lag=%s addressed=%s text=%r",
                            app_id, parsed.get("chat_id", ""),
                            "group" if is_group else "p2p",
                            parsed.get("sender_open_id", ""),
                            parsed.get("message_id", ""),
                            "?" if lag is None else f"{lag:.0f}s",
                            parsed["mentioned_bot"] if is_group else True,
                            (parsed.get("text") or "")[:60])
                        if self._should_drop_late(parsed, is_group, lag):
                            log.warning(
                                "[feishu:%s] late drop: msg=%s chat=%s lag=%.0fs "
                                "threshold=%.0fs text=%r",
                                app_id, parsed.get("message_id", ""),
                                parsed.get("chat_id", ""), lag, LATE_DROP_SECS,
                                (parsed.get("text") or "")[:60])
                            continue

                        msg_id = parsed.get("message_id", "")
                        # 热路径只查进程内去重集（与 HTTP 卡片回调共用），不逐条写库；
                        # 落库交给后台批量 flush。
                        if msg_id and not self._seen_check(app_id, msg_id):
                            continue

                        self._last_user_message_at = time.time()
                        t = asyncio.get_running_loop().create_task(
                            self._safe_handle(ctx, parsed, event_data))
                        self._handler_tasks.add(t)
                        t.add_done_callback(self._handler_tasks.discard)
                finally:
                    ping_task.cancel()
                    flush_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    try:
                        await flush_task
                    except (asyncio.CancelledError, Exception):
                        pass
        except asyncio.CancelledError:
            # 停机/租约让渡取消：原样放行（不得包成 ChannelError，否则会被误判为重连）
            raise
        except (ChannelError, PermanentChannelError):
            raise
        except Exception as e:
            raise _ws_failure(app_id, e) from e

        if ctx.cancelled:
            await asyncio.to_thread(self._seen_flush, app_id)
            return
        # 链路断开 → Supervisor 按退避重连（含空闲超时主动断开场景）
        self._seen_cleanup(app_id)
        raise ChannelError(f"ws closed: {self._cfg.raw.get('app_id', '')}")

    async def _resolve_bot_identity(self, app_id: str, app_secret: str) -> None:
        if self._bot_identity_resolved:
            return
        fetcher = self._bot_info_fetcher or _default_bot_info_fetcher
        try:
            open_id, user_id = await fetcher(app_id, app_secret)
        except Exception as e:   # noqa: BLE001 - 身份解析失败只降级，不阻断收消息
            log.warning("[feishu:%s] bot identity fetch failed: %r", app_id, e)
            return
        self._bot_open_id = str(open_id or "")
        self._bot_user_id = str(user_id or "")
        self._bot_identity_resolved = bool(self._bot_open_id or self._bot_user_id)
        if not self._bot_identity_resolved:
            log.warning("[feishu:%s] bot open_id unresolved — group @ gate degraded to legacy",
                        app_id)

    def _mention_hit(self, parsed: dict) -> bool:
        if not (self._bot_open_id or self._bot_user_id):
            return True
        hit_bot = False
        hit_all = False
        for m in (parsed.get("mentions") or []):
            if not isinstance(m, dict):
                continue
            if m.get("is_all"):
                hit_all = True
                continue
            if ((self._bot_open_id and m.get("open_id") == self._bot_open_id)
                    or (self._bot_user_id and m.get("user_id") == self._bot_user_id)):
                hit_bot = True
        return hit_bot or (hit_all and REPLY_ON_MENTION_ALL)

    def _should_drop_late(self, parsed: dict, is_group: bool, lag: float | None) -> bool:
        if LATE_DROP_SECS <= 0 or not is_group or lag is None or lag <= LATE_DROP_SECS:
            return False
        return not (parsed.get("text") or "").strip().startswith("/")

    async def _flush_seen_periodically(self, ctx: CancelContext, app_id: str) -> None:
        # 后台把热路径入队的去重消息批量落库；写库放线程池，不阻塞事件循环。
        while not ctx.cancelled:
            try:
                await asyncio.sleep(self._seen_flush_interval)
            except asyncio.CancelledError:
                return
            if ctx.cancelled:
                return
            await asyncio.to_thread(self._seen_flush, app_id)

    async def _ping_keepalive(self, ws, service_id: int, ctx: CancelContext,
                              app_id: str = "") -> None:
        while not ctx.cancelled:
            try:
                await asyncio.sleep(self._ping_interval)
                idle = time.time() - self._last_user_message_at
                if idle > self._idle_reconnect_secs:
                    log.info("[feishu:%s] idle %.0fs > %.0fs, forcing reconnect",
                             app_id or "-", idle, self._idle_reconnect_secs)
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    return
                ping = Frame()
                ping.method = FrameType.CONTROL.value
                ping.service = service_id
                ping.SeqID = 0
                ping.LogID = 0
                ping.headers.add(key="type", value=MessageType.PING.value)
                await ws.send(ping.SerializeToString())
            except asyncio.CancelledError:
                return
            except Exception:
                return

    def _handle_control(self, ws, frame) -> None:
        if _get_header(frame.headers, "type") != MessageType.PING.value:
            return

        async def _pong() -> None:
            try:
                for h in frame.headers:
                    if h.key == "type":
                        h.value = MessageType.PONG.value
                await ws.send(frame.SerializeToString())
            except Exception:
                pass

        try:
            asyncio.get_running_loop().create_task(_pong())
        except RuntimeError:
            pass

    async def _safe_handle(self, ctx: CancelContext, parsed: dict,
                           raw_event: dict) -> None:
        handler = self._cfg.inbound_handler
        if handler is None:
            return
        msg = parsed_to_inbound(parsed, raw_event)
        self.messages_handled.append(msg)
        async with self._semaphore:
            if ctx.cancelled:
                return
            try:
                exc = await handler(ctx, msg)
            except Exception as e:
                log.warning("[feishu] inbound handler crashed: %r", e)
                return
            if exc is not None:
                log.warning("[feishu] inbound handler infra error: %r", exc)

    async def disconnect(self) -> None:
        for t in list(self._handler_tasks):
            t.cancel()
        self._handler_tasks.clear()
        app_id = str(self._cfg.raw.get("app_id", ""))
        # 停机落一次待写，避免内存里已记下、尚未批量落库的消息丢失。
        await asyncio.to_thread(self._seen_flush, app_id)

    async def send(self, out: OutboundMessage) -> SendResult:
        return await self._sender.send(out)


__all__ = ["FeishuChannel", "PERMANENT_WS_ERROR_CODES"]
