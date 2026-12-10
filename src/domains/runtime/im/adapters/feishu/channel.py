"""飞书 Channel 实现（Issue #742 §2.2 / #760 P1）。

run_bot（feishu_async.py L1181-1431）生命周期硬功夫 A6 原样迁入 connect()：
  - 协议级 ping 禁用（ping_interval=None：飞书不回协议级 pong 会触发超时断连）；
  - 应用层 PING 保活（120s）+ 空闲 5min 强制重连（飞书停推事件检测）；
  - CONTROL PING 帧原位回写 PONG（WS 假死根因：TCP 未断但消息不再到达）；
  - 每 DATA 帧 ack 先行（解析失败也 ack，否则飞书用新 message_id 反复重投）；
  - seen 去重跨重启持久化（A3：内存 set + bot_seen_messages 表，上限 2000）；
  - fire-and-forget + semaphore 限流（A4：单 bot 慢消息不拖垮进程）；
  - 永久错误码 10002/10003/10014 → PermanentChannelError（A5 短路）；
  - 重连后 lease 复查（问题 A：token 失配 → 优雅退出让渡）。

注入点全部可替身（endpoint_fetcher / ws_connect / lease_checker /
seen 持久化钩子），测试不触网。
"""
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

# 永久错误码短路（A5）：WS 端点 10002/10003/10014（app 不存在/secret 无效）
PERMANENT_WS_ERROR_CODES = ("10002", "10003", "10014")

PING_INTERVAL = 120.0        # 应用层 PING 保活周期（lark-oapi SDK 同款）

# 空闲超时：原设计 5 分钟无用户消息就主动断开换新 URL（"飞书停推事件"检测）。
# 但十几个 app 全量每 5 分钟断一次 = 全天候自造断连窗口，而飞书只在长连接在线时
# 投递事件、断连期间的留在它侧队列里等重连补推（实测补推够晚约 65 分钟才落地）。
# 默认放宽到 30 分钟，且保留 env 覆盖用于回滚。
IDLE_RECONNECT_SECS = float(os.getenv("FEISHU_IDLE_RECONNECT_SECS", "1800"))
SEEN_MAX = 2000              # A3：内存去重集上限（超出裁剪至一半）

# @所有人 是否算"点名本机器人"：默认不算（群里一条 @所有人 公告不该触发回复/绑定卡）。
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
    """从异常链里取 WS 关闭码（只认 websockets ConnectionClosed / Close 帧）。"""
    visited: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        # 先看 rcvd/sent 的 Close 帧，再看对象自身：websockets 13.1+ 已弃用
        # ConnectionClosed.code（等价于 rcvd/sent 的 code），避免在日志里刷弃用警告。
        for holder in (getattr(cur, "rcvd", None), getattr(cur, "sent", None), cur):
            if not isinstance(holder, _WS_CLOSE_SOURCES):
                continue
            code = getattr(holder, "code", None)
            if isinstance(code, int):
                return code
        cur = cur.__cause__ or cur.__context__
    return None


def _ws_failure(app_id: str, exc: BaseException) -> ChannelError:
    """传输层异常 → 契约异常：3001 归为并发注册冲突，带关闭码的归为 WS 关闭，其余为普通链路失败。

    保留原始异常在 cause 链（``raise ... from exc``），真实 bug 仍可排查。
    Issue #3795：携带关闭码（飞书 3003 ping timeout 等）的关闭不再降格成无码 ChannelError，
    由 Supervisor 按 ``ws_close_<code>`` 归因 —— 否则看板上「服务端主动关闭」与
    「网络抖动」不可区分。
    """
    code = _ws_close_code(exc)
    if code in REGISTER_CONFLICT_CLOSE_CODES:
        return ChannelRegistrationConflict(
            f"feishu ws register conflict: app={app_id} close_code={code} ({exc})")
    if code is None:
        return ChannelError(f"feishu ws failed: app={app_id} ({exc!r})")
    return ChannelWsClosed(
        f"feishu ws failed: app={app_id} ws closed code={code} ({exc!r})",
        close_code=code)


# 解析/帧辅助（原 feishu_async.py 抽出，见专题当前无 legacy 依赖）；
# seen 去重持久化在中立 seen_store（BotContext 也用同一份实现）。
from .wire import (_build_ack_frame, _get_header, _parse_card_action, _parse_event,
                    apply_card_chat_type)  # noqa: E402
from ...seen_store import (  # noqa: E402
    _cleanup_seen_msg_ids, _load_seen_msg_ids, _persist_seen_msg_id,
)

EndpointFetcher = Callable[[str, str], Awaitable[tuple]]
LeaseChecker = Callable[[], bool]
BotInfoFetcher = Callable[[str, str], Awaitable[tuple]]


def _inbound_lag_secs(create_time: Any) -> float | None:
    """事件原始发送时间（ms，字符串/数字）→ 距现在的秒数；取不到返回 None。"""
    try:
        ms = float(str(create_time or "").strip())
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return max(0.0, time.time() - ms / 1000.0)


async def _default_bot_info_fetcher(app_id: str, app_secret: str) -> tuple:
    """取本 app 的 bot 身份（open_id / user_id），用于判断群消息是否 @ 了自己。

    与 endpoint 一样用短生命周期客户端，用完即关（避免 Unclosed client session）。
    """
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
    """取飞书 WS 动态端点（短生命周期 API 客户端，**用完即关**）。

    Issue #3897 D：原实现在 `connect()` 里现场 `FeishuAsync()`（自建 aiohttp session）
    并挂在闭包里永不 close → `Unclosed client session`（生产 mgmt 1 小时 12 条）。
    endpoint 只在每次建连时取一次，不需要常驻连接池；`finally` 保证异常路径也关闭。
    """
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
    """飞书 WS 长连接渠道。connect() = run_bot 生命周期迁移（A6）。"""

    def __init__(
        self,
        cfg: ChannelConfig,
        sender: FeishuSender,
        *,
        endpoint_fetcher: Optional[EndpointFetcher] = None,
        ws_connect: Optional[Callable] = None,
        lease_checker: Optional[LeaseChecker] = None,
        seen_loader: Callable = _load_seen_msg_ids,
        seen_persist: Callable = _persist_seen_msg_id,
        seen_cleanup: Callable = _cleanup_seen_msg_ids,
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
        self._seen_loader = seen_loader
        self._seen_persist = seen_persist
        self._seen_cleanup = seen_cleanup
        self._bot_info_fetcher = bot_info_fetcher
        # 卡片回调没有 chat_type：装配层注入 chat_id → 是否群 的回查函数（可为 async）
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
        self.messages_handled: list = []   # 测试观察哨

    def type(self) -> Type:
        return Type.FEISHU

    def capabilities(self) -> Capability:
        return self._sender.capabilities()

    async def connect(self, ctx: CancelContext) -> None:
        """阻塞运行接收循环直到 ctx 取消/链路断开。

        链路断开 → raise ChannelError（Supervisor 指数退避重连）；
        永久失败 → raise PermanentChannelError（Supervisor 置 revoked）；
        lease 失配 → 正常 return（优雅让渡，scan 周期后由归属实例接管）。
        必须容忍在新 ctx 上被重复调用（继承 run_bot 语义）。
        """
        app_id = str(self._cfg.raw.get("app_id", ""))
        app_secret = str(self._cfg.raw.get("app_secret", ""))
        if self._endpoint is None:
            # 默认端点：短生命周期 FeishuAsync 客户端（get_ws_endpoint 签名适配）。
            # Issue #3897 D：客户端在 `_default_endpoint_fetcher` 内用完即 close，
            # 不再把自带 aiohttp session 的实例挂在闭包里泄漏。
            self._endpoint = _default_endpoint_fetcher

        if not ctx.cancelled and self._lease_checker is not None:
            # 问题 A：连接前复查 lease 是否还在自己手里（token 失配 → 让渡）
            try:
                if not self._lease_checker():
                    log.info("[feishu:%s] lease lost, graceful handover", app_id)
                    return
            except Exception as e:
                log.warning("[feishu:%s] lease check error: %s", app_id, e)

        seen: set = self._seen_loader(app_id)   # A3：跨重启去重恢复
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
                self._last_user_message_at = time.time()   # 空闲宽限期初始化（PITFALL）
                # @ 判定依赖本 app 的 bot open_id；解析失败不阻断收消息（退化为旧口径）
                await self._resolve_bot_identity(app_id, app_secret)
                log.info("[feishu:%s] ws connected (bot_open_id=%s, idle_threshold=%.0fs)",
                         app_id, self._bot_open_id or "-", self._idle_reconnect_secs)
                ping_task = asyncio.get_running_loop().create_task(
                    self._ping_keepalive(ws, _ws_service_id, ctx, app_id))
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

                        # ⚠️ payload 提取必须先于 ack：_build_ack_frame 会原位改写
                        # frame.payload（legacy run_bot 同序：先解析后 ack）
                        event_data: dict = {}
                        try:
                            event_data = json.loads(
                                frame.payload.decode("utf-8") if frame.payload else "")
                        except Exception:
                            event_data = {}

                        # ack 先行：无论消息是否被处理都必须回传，否则飞书反复重投
                        # （解析失败也 ack，防重投死循环）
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
                        # 卡片回调解析不出群/私聊：回查会话再判定（群里点按钮必须按群处理）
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
                            # 迟到补推的群广播（非命令）不再回话：几分钟前的"通知"
                            # 现在回一句只会制造噪声，且会顺手触发绑定卡/建会话。
                            log.warning(
                                "[feishu:%s] late drop: msg=%s chat=%s lag=%.0fs "
                                "threshold=%.0fs text=%r",
                                app_id, parsed.get("message_id", ""),
                                parsed.get("chat_id", ""), lag, LATE_DROP_SECS,
                                (parsed.get("text") or "")[:60])
                            continue

                        msg_id = parsed.get("message_id", "")
                        if msg_id:
                            if msg_id in seen:
                                continue
                            seen.add(msg_id)
                            self._seen_persist(app_id, msg_id)
                            if len(seen) > SEEN_MAX:
                                seen = set(list(seen)[-int(SEEN_MAX / 2):])

                        self._last_user_message_at = time.time()
                        t = asyncio.get_running_loop().create_task(
                            self._safe_handle(ctx, parsed, event_data))
                        self._handler_tasks.add(t)
                        t.add_done_callback(self._handler_tasks.discard)
                finally:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
        except asyncio.CancelledError:
            # 停机/租约让渡取消：原样放行（不得包成 ChannelError，否则会被误判为重连）
            raise
        except (ChannelError, PermanentChannelError):
            raise                     # 已归一的契约异常原样透传
        except Exception as e:
            # Issue #3698：握手/接收循环里冒出的传输层异常（websockets
            # ConnectionClosedError(3001 too many connections)、BrokenPipeError…）
            # 必须在此归一为 ChannelError；否则会穿透到 Supervisor 的通用 except，
            # 被打成 "channel crashed (unexpected)" 全栈 ERROR。
            raise _ws_failure(app_id, e) from e

        if ctx.cancelled:
            return
        # 链路断开 → Supervisor 按退避重连（含空闲超时主动断开场景）
        self._seen_cleanup(app_id)
        raise ChannelError(f"ws closed: {self._cfg.raw.get('app_id', '')}")

    async def _resolve_bot_identity(self, app_id: str, app_secret: str) -> None:
        """解析并缓存本 app 的 bot open_id/user_id（@ 判定真源，/open-apis/bot/v3/info）。"""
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
        """mentions 是否命中本 bot。身份未知时返回 True（退化为修复前口径，不吞消息）。

        @所有人 单独判定：默认不响应（REPLY_ON_MENTION_ALL），避免群里一条广播
        公告被当成"点名找我"。
        """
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
        """迟到补推的群广播直接丢（命令除外）。0 关闭；私聊不丢。"""
        if LATE_DROP_SECS <= 0 or not is_group or lag is None or lag <= LATE_DROP_SECS:
            return False
        return not (parsed.get("text") or "").strip().startswith("/")

    async def _ping_keepalive(self, ws, service_id: int, ctx: CancelContext,
                              app_id: str = "") -> None:
        """应用层 PING 保活：每 120s 发 PING；空闲超 idle 阈值主动断开换新 URL。"""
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
        """CONTROL 帧处理：飞书发 PING → 原位回写 PONG（不回会被判死连接停推）。"""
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
        """A4：semaphore 限流 + 异常隔离；handler 返回异常仅代表基础设施失败。"""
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
                # 基础设施失败（产品性丢弃为 None）：记日志，重投递依赖去重 release 语义
                log.warning("[feishu] inbound handler infra error: %r", exc)

    async def disconnect(self) -> None:
        for t in list(self._handler_tasks):
            t.cancel()
        self._handler_tasks.clear()

    async def send(self, out: OutboundMessage) -> SendResult:
        return await self._sender.send(out)


__all__ = ["FeishuChannel", "PERMANENT_WS_ERROR_CODES"]
