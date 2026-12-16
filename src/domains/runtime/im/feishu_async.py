
import json, asyncio, time, logging, re

from dataclasses import dataclass, field

from enum import Enum

from typing import Callable, Awaitable, Optional, Any

import aiohttp

import websockets

from lark_oapi.ws.pb.pbbp2_pb2 import Frame

from lark_oapi.ws.enum import FrameType, MessageType

from src.kernel.config import log
from src.kernel.owner_db import db_pair

# 本文件属 runtime 域，IM 引擎由 mgmt 进程启动执行：bot_seen_messages /
# global_im_bot_config / chat_agent_session / devops_agent_session 都是 runtime 基表，
# 进程本域连接会 1146（bot 去重、lease、凭证加载全断）。绑 runtime owner 代理：
# 单库/无 DSN 拓扑自动回落 session_manager.db，零回归。
db, db_lock = db_pair("runtime")

from src.domains.runtime.im import feishu_async_repo as _fs_repo
from src.domains.runtime.im.lark_md import to_lark_elements
# Issue #6203：websockets 15.x 在「握手未完成即断开」时会对未初始化的
# ClientConnection 调 connection_lost 并访问缺失的 recv_messages。守卫幂等，
# 导入即装，覆盖本文件全部 websockets.connect 入口（12.x 无该类时静默跳过）。
from src.domains.runtime.im.ws_connection_lost_guard import install as _install_ws_lost_guard

_install_ws_lost_guard()

FEISHU_BASE = "https://open.feishu.cn/open-apis"

WS_ENDPOINT_URL = "https://open.feishu.cn/callback/ws/endpoint"

# Issue #7100 R3：去重助手由 seen_store 单一持有。
# 本模块只消费：热路径 check_and_mark_seen（内存），后台 flush_seen_msg_ids（批量落库），
# 过期清理 cleanup_seen_msg_ids；冷启动由 seen_store 在首条消息时查 DB。
from src.domains.runtime.im.seen_store import (
    SEEN_FLUSH_INTERVAL_SECS,
    check_and_mark_seen,
    cleanup_seen_msg_ids,
    flush_seen_msg_ids,
)

# 飞书卡片消息请求体上限 30KB（超了报 230025 消息体长度超限）。
# 10000 字回复 ≈ 30KB UTF-8 正文，json 后必然溢出 → 正文按 6000 字符切多张卡片顺序发送。
FEISHU_CARD_TEXT_CHARS = 6000
# 单个卡片元素（div/lark_md）内部 to_lark_md 还会按 max_len 截断，长单行必须先切到这个粒度
FEISHU_ELEMENT_CHARS = 2000

# 飞书「收件人永久不可达」错误码：重试同一收件人不会恢复，按 (bot, receive_id) 记终态，
# 避免同一死地址按卡片发送频次反复重试刷日志（Issue #6710：230013 实测 20 条/小时 WARNING）。
FEISHU_UNREACHABLE_CODES = {
    230013: "bot_no_availability",   # Bot has NO availability to this user（应用可用范围未覆盖该用户）
    230002: "bot_not_in_chat",       # Bot/User can NOT be out of the chat（bot 不在该会话）
    230001: "invalid_receive_id",    # Invalid receive_id
}
# 230013 是用户级：换 open_id 重发同一用户同样不可达，调用方不得再回落。
FEISHU_USER_UNREACHABLE_CODES = frozenset({230013})
# 终态后的长退避：恢复靠人工在飞书开放平台调整应用可用范围/发布，小时级窗口足够避开刷屏。
FEISHU_UNREACHABLE_BACKOFF_SECONDS = 6 * 3600.0


def _card_text_parts(text: str, budget: int = FEISHU_CARD_TEXT_CHARS) -> list[str]:
    text = text or ""
    if len(text) <= budget:
        return [text]
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.split("\n"):
        while len(line) > FEISHU_ELEMENT_CHARS:
            # 单行超元素上限：单独硬切出一块，避免 to_lark_elements 元素级截断丢内容
            if buf:
                parts.append("\n".join(buf))
                buf, size = [], 0
            parts.append(line[:FEISHU_ELEMENT_CHARS])
            line = line[FEISHU_ELEMENT_CHARS:]
        if buf and size + len(line) + 1 > budget:
            parts.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        parts.append("\n".join(buf))
    return parts or [""]

class BotState(Enum):
    IDLE = "idle"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"
    FAILED = "failed"

@dataclass
class BotMetrics:
    messages_received: int = 0
    messages_sent: int = 0
    messages_failed: int = 0
    messages_unreachable: int = 0
    reconnect_count: int = 0
    last_message_at: float = 0.0
    last_user_message_at: float = 0.0
    connected_at: float = 0.0
    last_error: str = ""
    disconnect_reasons: dict = field(default_factory=dict)
    # 收件人终态（Issue #6710）：receive_id -> {code, reason, at, until}
    unreachable_targets: dict = field(default_factory=dict)

    def unreachable_until(self, receive_id: str) -> float:
        return float((self.unreachable_targets.get(receive_id) or {}).get("until") or 0.0)

    def record_unreachable(self, receive_id: str, code: int, reason: str,
                           backoff: float) -> bool:
        # 只写终态与退避，不计 messages_unreachable：计数按一次投递的终局记，
        # 由投递方在整次调用失败时 note_unreachable()。返回是否首次写该收件人。
        now = time.time()
        prev = self.unreachable_targets.get(receive_id) or {}
        self.unreachable_targets[receive_id] = {
            "code": code,
            "reason": reason,
            "at": float(prev.get("at") or now),
            "until": now + backoff,
        }
        return not prev

    def note_unreachable(self) -> None:
        self.messages_unreachable += 1

    def clear_unreachable(self, receive_id: str) -> bool:
        # 发送成功即解除终态：收件人恢复后无需等退避到期
        return self.unreachable_targets.pop(receive_id, None) is not None

    def to_dict(self) -> dict:
        return {
            "messages_received": self.messages_received,
            "messages_sent": self.messages_sent,
            "messages_failed": self.messages_failed,
            "messages_unreachable": self.messages_unreachable,
            "reconnect_count": self.reconnect_count,
            "last_message_at": self.last_message_at,
            "connected_at": self.connected_at,
            "last_error": self.last_error,
            "disconnect_reasons": dict(self.disconnect_reasons),
            "unreachable_targets": dict(self.unreachable_targets),
        }

@dataclass
class BotContext:
    app_id: str
    app_secret: str
    bot_type: str = "chat_bot"
    name: str = ""

    state: BotState = BotState.IDLE
    metrics: BotMetrics = field(default_factory=BotMetrics)

    token: str = ""
    token_expire: float = 0.0

    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(20))
    max_concurrent: int = 20

    reconnect_delay: float = 2.0
    max_reconnect_delay: float = 15.0
    stop_reason: str = ""
    # websockets 协议级 ping 禁用（None）：飞书 WS 不回协议级 pong，会导致 ping_timeout 断连。
    ws_ping_interval: float = 0.0

    _task: Optional[asyncio.Task] = None
    _ws: Optional[Any] = None
    _session: Optional[aiohttp.ClientSession] = None
    _running: bool = False
    _handle_tasks: set = field(default_factory=set)

    def __post_init__(self):
        if not self.name:
            self.name = f"{self.bot_type}_{self.app_id[:12]}"
        self.semaphore = asyncio.Semaphore(self.max_concurrent)

    @property
    def is_connected(self) -> bool:
        return self.state == BotState.CONNECTED

    def to_dict(self) -> dict:
        return {
            "app_id": self.app_id,
            "bot_type": self.bot_type,
            "name": self.name,
            "state": self.state.value,
            "metrics": self.metrics.to_dict(),
            "max_concurrent": self.max_concurrent,
        }

def _fetch_gitcode_collaborators(owner: str, repo: str, api_token: str) -> list:
    collabs = []
    import urllib.request
    page = 1
    while True:
        req = urllib.request.Request(
            f"https://gitcode.com/api/v5/repos/{owner}/{repo}/collaborators?per_page=100&page={page}",
            headers={"Authorization": f"Bearer {api_token}"},
        )
        data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        if not data:
            break
        collabs.extend(data)
        page += 1
    return collabs

def _fetch_github_collaborators(owner: str, repo: str, api_token: str) -> list:
    collabs = []
    import urllib.request
    page = 1
    while True:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{owner}/{repo}/collaborators?per_page=100&page={page}",
            headers={"Authorization": f"Bearer {api_token}",
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "Grape-DevOps"},
        )
        data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        if not data:
            break
        collabs.extend(data)
        page += 1
    return collabs

def _resolve_uid_by_platform_login(login: str, provider: str) -> int:
    from src.domains.mgmt import public as _mgmt_public_eil
    return _mgmt_public_eil.external_user_id_by_login(provider, login)

class FeishuAsync:

    def __init__(self, session: aiohttp.ClientSession = None):
        self._session = session
        self._own_session = session is None
        # chat_id → (过期时间, 是否群)：卡片回调解析层拿不到 chat_type，只能回查会话
        self._chat_kind_cache: dict = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=5),
                connector=aiohttp.TCPConnector(limit=200, limit_per_host=20),
            )
            self._own_session = True
        return self._session

    async def close(self):
        if self._own_session and self._session and not self._session.closed:
            await self._session.close()


    async def get_tenant_token(self, ctx: BotContext) -> str:
        now = time.time()
        if ctx.token and now < ctx.token_expire:
            return ctx.token

        session = await self._get_session()
        url = f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal"
        payload = {"app_id": ctx.app_id, "app_secret": ctx.app_secret}
        try:
            async with session.post(url, json=payload) as resp:
                data = await resp.json()
                token = data.get("tenant_access_token", "")
                expire = data.get("expire", 7200)
                if token:
                    ctx.token = token
                    ctx.token_expire = now + expire - 300
                    return token
                ctx.metrics.last_error = f"token api error: code={data.get('code')}"
        except Exception as e:
            ctx.metrics.last_error = f"token error: {e}"
            log.warning(f"[{ctx.name}] token error: {e}")
        return ""

    # WS endpoint 永久失败错误码（凭证无效/App 不存在，重试无意义）

    _WS_PERMANENT_ERROR_CODES = frozenset({10002, 10014, 10003})

    async def get_ws_endpoint(self, ctx: BotContext) -> tuple[str, int]:
        session = await self._get_session()
        payload = {"AppID": ctx.app_id, "AppSecret": ctx.app_secret}
        try:
            async with session.post(
                WS_ENDPOINT_URL, json=payload,
                headers={"User-Agent": "devops-bot/2.0"},
            ) as resp:
                data = await resp.json()
                code = data.get("code", 0)
                if code == 0:
                    return data.get("data", {}).get("URL", ""), 0
                ctx.metrics.last_error = f"endpoint api error: code={code}"
                return "", code
        except Exception as e:
            ctx.metrics.last_error = f"endpoint error: {e}"
            log.warning(f"[{ctx.name}] endpoint error: {e}")
        return "", -1


    async def _ensure_token(self, ctx: BotContext) -> str:
        token = await self.get_tenant_token(ctx)
        if not token:
            log.warning(f"[{ctx.name}] no token available")
        return token

    async def reply_text(self, ctx: BotContext, message_id: str, text: str) -> str:
        token = await self._ensure_token(ctx)
        if not token:
            return ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply"
        payload = {
            "msg_type": "text",
            "content": json.dumps({"text": text[:2000]}, ensure_ascii=False),
        }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                _code = data.get("code", 0)
                reply_id = data.get("data", {}).get("message_id", "")
                if _code != 0:
                    ctx.metrics.messages_failed += 1
                    ctx.metrics.last_error = f"reply_text api code={_code}: {data.get('msg','')}"
                    log.warning(f"[{ctx.name}] reply_text failed: code={_code} msg={data.get('msg','')} text={text[:50]}")
                else:
                    ctx.metrics.messages_sent += 1
                    log.info(f"[{ctx.name}] reply_text ok: text={text[:50]}")
                return reply_id
        except Exception as e:
            ctx.metrics.messages_failed += 1
            ctx.metrics.last_error = f"reply_text error: {e}"
            log.warning(f"[{ctx.name}] reply_text exception: {e}")
        return ""

    async def reply_card(self, ctx: BotContext, message_id: str, text: str,
                         title: str = "DevOps Bot", template: str = "blue") -> str:
        token = await self._ensure_token(ctx)
        if not token:
            return ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply"
        headers = {"Authorization": f"Bearer {token}"}
        # 与 send_card_to_chat 同口径：正文按 6000 字符切块，超 30KB 拆多张卡片续发
        parts = _card_text_parts(text)
        total = len(parts)
        first_msg_id = ""
        for idx, part in enumerate(parts):
            elements = to_lark_elements(part, 2000)
            elements.append({
                "tag": "action",
                "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "❓ 帮助"}, "value": {"cmd": "/help"}}]
            })
            _title = title if idx == 0 else f"{title}（续 {idx+1}/{total}）"
            card = {
                "elements": elements,
                "header": {"title": {"tag": "plain_text", "content": _title}, "template": template},
            }
            payload = {
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            }
            try:
                async with session.post(url, json=payload, headers=headers) as resp:
                    data = await resp.json()
                    _code = data.get("code", 0)
                    if _code != 0:
                        ctx.metrics.messages_failed += 1
                        ctx.metrics.last_error = f"reply_card api code={_code}: {data.get('msg','')}"
                        log.warning(f"[{ctx.name}] reply_card api error: code={_code} msg={data.get('msg','')} msg_id={message_id} part={idx+1}/{total}")
                        return first_msg_id
                    reply_id = data.get("data", {}).get("message_id", "")
                    ctx.metrics.messages_sent += 1
                    log.debug(f"[{ctx.name}] reply_card: part={idx+1}/{total} {part[:50]}")
                    first_msg_id = first_msg_id or reply_id
            except Exception as e:
                ctx.metrics.messages_failed += 1
                ctx.metrics.last_error = f"reply_card error: {e}"
                log.warning(f"[{ctx.name}] reply_card failed: {e}")
                return first_msg_id
        return first_msg_id

    async def download_image(self, ctx: BotContext, image_key: str, message_id: str = "") -> bytes:
        token = await self._ensure_token(ctx)
        if not token:
            return b""
        session = await self._get_session()
        headers = {"Authorization": f"Bearer {token}"}

        if message_id and message_id.startswith("om_"):
            url1 = f"{FEISHU_BASE}/im/v1/messages/{message_id}/resources/{image_key}?type=image"
            try:
                async with session.get(url1, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        log.info(f"[{ctx.name}] downloaded image via resources API: {len(data)} bytes")
                        return data
                    else:
                        log.warning(f"[{ctx.name}] resources API download: HTTP {resp.status}, trying images API")
            except Exception as e:
                log.warning(f"[{ctx.name}] resources API error: {e}, trying images API")

        # 方法2：图片 API（降级方案）
        url2 = f"{FEISHU_BASE}/im/v1/images/{image_key}?image_type=message"
        try:
            async with session.get(url2, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    log.info(f"[{ctx.name}] downloaded image via images API: {len(data)} bytes")
                    return data
                else:
                    body_text = await resp.text()
                    log.warning(f"[{ctx.name}] download image failed: HTTP {resp.status} - {body_text[:200]}")
                    return b""
        except Exception as e:
            log.warning(f"[{ctx.name}] download image error: {e}")
            return b""

    async def download_file(self, ctx: BotContext, file_key: str, message_id: str = "", file_type: str = "file") -> bytes:
        token = await self._ensure_token(ctx)
        if not token:
            return b""
        session = await self._get_session()
        headers = {"Authorization": f"Bearer {token}"}

        if message_id and message_id.startswith("om_"):
            url = f"{FEISHU_BASE}/im/v1/messages/{message_id}/resources/{file_key}?type={file_type}"
            try:
                async with session.get(url, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        log.info(f"[{ctx.name}] downloaded {file_type} via resources API: {len(data)} bytes")
                        return data
                    else:
                        body_text = await resp.text()
                        log.warning(f"[{ctx.name}] download {file_type} failed: HTTP {resp.status} - {body_text[:200]}")
            except Exception as e:
                log.warning(f"[{ctx.name}] download {file_type} error: {e}")
        else:
            log.warning(f"[{ctx.name}] download {file_type}: no valid message_id for resources API")

        return b""

    async def send_card_to_chat(self, ctx: BotContext, chat_id: str, text: str,
                                    title: str = "DevOps Bot", template: str = "blue",
                                    fallback_open_id: str = "", actions: list | None = None, *,
                                    on_unreachable: Callable[[], None] | None = None) -> str:
            # 主动发卡片到聊天（非 reply）。fallback_open_id 用于 P2P：chat_id 被飞书判
            # 230001（id 类型不对）时改投 open_id；本次改投失败才算终局不可达。
            token = await self._ensure_token(ctx)
            if not token:
                return ""
            session = await self._get_session()
            # 正文按 6000 字符切块：飞书卡片请求体上限 30KB（超了报 230025），
            # 10000 字回复拆成多张卡片顺序发送。
            parts = _card_text_parts(text)
            total = len(parts)
            headers = {"Authorization": f"Bearer {token}"}
            first_msg_id = ""
            permanent_hit = False
            new_terminals: list[tuple[str, str, int]] = []
            tried = False
            for rid, rtype in ((chat_id, "chat_id"), (fallback_open_id, "open_id")):
                if not rid:
                    continue
                if self._skip_backoff(ctx, "send_card_to_chat", rtype, rid):
                    continue
                tried = True
                leg_code = 0
                err = ""
                for idx, part in enumerate(parts):
                    elements = to_lark_elements(part, 2000)
                    elements.append({
                        "tag": "action",
                        "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "❓ 帮助"}, "value": {"cmd": "/help"}}]
                    })
                    if actions and idx == 0:
                        elements.append({"tag": "action", "actions": actions})
                    _title = title if idx == 0 else f"{title}（续 {idx+1}/{total}）"
                    card = {
                        "elements": elements,
                        "header": {"title": {"tag": "plain_text", "content": _title}, "template": template},
                    }
                    # receive_id 走请求体（query 里带 receive_id 的旧写法会被飞书判 230001）。
                    msg_id, code, err = await self._post_chat_card(
                        ctx, session, headers, rid, card_content=json.dumps(card, ensure_ascii=False),
                        by_open_id=(rtype == "open_id"))
                    if code != 0:
                        leg_code = code
                        break
                    ctx.metrics.messages_sent += 1
                    self._note_reachable(ctx, "send_card_to_chat", rtype, rid)
                    log.info(f"[{ctx.name}] send_card_to_chat({rtype}) ok: msg_id={msg_id} "
                             f"part={idx+1}/{total}")
                    first_msg_id = first_msg_id or msg_id
                if leg_code == 0:
                    return first_msg_id
                if rtype == "chat_id" and leg_code == 230001 and fallback_open_id:
                    # chat_id 只是 id 类型不对，改投 open_id 后再判终局
                    log.info(f"[{ctx.name}] chat_id rejected (P2P), retrying with "
                             f"open_id={fallback_open_id[:20]}")
                    continue
                if self._record_send_failure(ctx, "send_card_to_chat", rid, rtype, leg_code, err):
                    new_terminals.append((rtype, rid, leg_code))
                if leg_code in FEISHU_UNREACHABLE_CODES:
                    permanent_hit = True
                    if leg_code in FEISHU_USER_UNREACHABLE_CODES:
                        # 用户级不可达：同一用户的 open_id 同样死，静默写终态免下次重发
                        if fallback_open_id and fallback_open_id != rid:
                            ctx.metrics.record_unreachable(
                                fallback_open_id, leg_code, FEISHU_UNREACHABLE_CODES[leg_code],
                                FEISHU_UNREACHABLE_BACKOFF_SECONDS)
                        break
                break           # 瞬时错误：card 路径不换 id 类型
            if tried:
                ctx.metrics.messages_failed += 1
                if permanent_hit:
                    self._note_delivery_unreachable(ctx, "send_card_to_chat", new_terminals,
                                                    on_unreachable)
            return first_msg_id

    async def _post_chat_card(self, ctx: BotContext, session, headers: dict, rid: str,
                              card_content: str, by_open_id: bool = False):
        rtype = "open_id" if by_open_id else "chat_id"
        url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type={rtype}"
        payload = {"receive_id": rid, "msg_type": "interactive", "content": card_content}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                return (data.get("data", {}).get("message_id", ""),
                        data.get("code", -1), data.get("msg", ""))
        except Exception as e:
            return "", -2, str(e)

    def _skip_backoff(self, ctx: BotContext, where: str, rtype: str, receive_id: str) -> bool:
        # 终态未到期：不再向同一死地址发请求，只留一条 DEBUG
        until = ctx.metrics.unreachable_until(receive_id)
        if until <= time.time():
            return False
        log.debug(f"[{ctx.name}] {where}({rtype}) skipped: receive_id={receive_id} unreachable "
                  f"until {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(until))}")
        return True

    def _note_reachable(self, ctx: BotContext, where: str, rtype: str, receive_id: str) -> None:
        if ctx.metrics.clear_unreachable(receive_id):
            log.info(f"[{ctx.name}] {where}({rtype}) reachable again: receive_id={receive_id}")

    def _record_send_failure(self, ctx: BotContext, where: str, receive_id: str, rtype: str,
                             code: int, msg: str) -> bool:
        """记一条失败腿：永久不可达写 (bot, receive_id) 终态、返回是否首次写；
        瞬时错误打 WARNING 便于观察链路抖动。metrics 与 ERROR 由整次投递的终局统一记，
        回落成功的收件人不计失败、不发 ERROR，一条投递也不重复计数。
        """
        ctx.metrics.last_error = f"{where}({rtype}) code={code}: {msg}"
        reason = FEISHU_UNREACHABLE_CODES.get(code)
        if reason is None:
            log.warning(f"[{ctx.name}] {where}({rtype}) failed: code={code} msg={msg} "
                        f"receive_id={receive_id}")
            return False
        return ctx.metrics.record_unreachable(receive_id, code, reason,
                                              FEISHU_UNREACHABLE_BACKOFF_SECONDS)

    def _note_delivery_unreachable(self, ctx: BotContext, where: str,
                                   terminals: list[tuple[str, str, int]],
                                   on_unreachable: Callable[[], None] | None) -> None:
        # 一次投递终局不可达：计一次，只对本次新写终态的收件人各打一条 ERROR
        ctx.metrics.note_unreachable()
        if on_unreachable is not None:
            on_unreachable()
        hours = FEISHU_UNREACHABLE_BACKOFF_SECONDS / 3600
        for rtype, receive_id, code in terminals:
            reason = FEISHU_UNREACHABLE_CODES.get(code, "")
            log.error(f"[{ctx.name}] {where}({rtype}) unreachable: code={code}({reason}) "
                      f"receive_id={receive_id}；修复方式：在飞书开放平台把应用可用范围/发布版本"
                      f"覆盖该用户或会话，恢复后自动重试；{hours:.0f} 小时内不再向该收件人发送")

    async def send_card_raw_to_chat(self, ctx: BotContext, chat_id: str, card: dict,
                                    fallback_open_id: str = "", *,
                                    on_unreachable: Callable[[], None] | None = None) -> str:
        content = json.dumps(card, ensure_ascii=False)
        permanent_hit = False
        new_terminals: list[tuple[str, str, int]] = []
        tried = False
        for rid, rtype in ((chat_id, "chat_id"), (fallback_open_id, "open_id")):
            if not rid:
                continue
            if self._skip_backoff(ctx, "send_card_raw_to_chat", rtype, rid):
                continue
            token = await self._ensure_token(ctx)
            if not token:
                return ""
            session = await self._get_session()
            url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type={rtype}"
            payload = {"receive_id": rid, "msg_type": "interactive", "content": content}
            headers = {"Authorization": f"Bearer {token}"}
            tried = True
            try:
                async with session.post(url, json=payload, headers=headers) as resp:
                    data = await resp.json()
                    code = data.get("code", -1)
                    msg_id = (data.get("data") or {}).get("message_id", "")
                    if code == 0:
                        ctx.metrics.messages_sent += 1
                        self._note_reachable(ctx, "send_card_raw_to_chat", rtype, rid)
                        log.info(f"[{ctx.name}] send_card_raw_to_chat({rtype}) ok: msg_id={msg_id}")
                        return msg_id or "ok"
                    if self._record_send_failure(ctx, "send_card_raw_to_chat", rid, rtype,
                                                 code, data.get("msg", "")):
                        new_terminals.append((rtype, rid, code))
                    if code in FEISHU_UNREACHABLE_CODES:
                        permanent_hit = True
                        if code in FEISHU_USER_UNREACHABLE_CODES:
                            # 用户级不可达：同一用户的 open_id 同样死，静默写终态免下次重发
                            if fallback_open_id and fallback_open_id != rid:
                                ctx.metrics.record_unreachable(
                                    fallback_open_id, code, FEISHU_UNREACHABLE_CODES[code],
                                    FEISHU_UNREACHABLE_BACKOFF_SECONDS)
                            break
            except Exception as e:  # noqa: BLE001 - 逐通道回落，最后返回空
                log.warning(f"[{ctx.name}] send_card_raw_to_chat({rtype}) error: {e}")
        if tried:
            ctx.metrics.messages_failed += 1
            if permanent_hit:
                self._note_delivery_unreachable(ctx, "send_card_raw_to_chat", new_terminals,
                                                on_unreachable)
        return ""

    async def send_text_to_user(self, ctx: BotContext, open_id: str, text: str) -> str:
        token = await self._ensure_token(ctx)
        if not token:
            return ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type=open_id"
        payload = {
            "receive_id": open_id,
            "msg_type": "text",
            "content": json.dumps({"text": text[:2000]}, ensure_ascii=False),
        }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                msg_id = data.get("data", {}).get("message_id", "")
                ctx.metrics.messages_sent += 1
                return msg_id
        except Exception as e:
            ctx.metrics.messages_failed += 1
            log.warning(f"[{ctx.name}] send_text_to_user failed: {e}")
        return ""

    _SHORTCUT_MENU = [
        {"name": "📖 帮助", "action": {"tag": "message", "text": "/help"}},
        {"name": "🔄 新建对话", "action": {"tag": "message", "text": "/new"}},
        {"name": "📁 选择仓库", "action": {"tag": "message", "text": "/repo"}},
        {"name": "📋 任务列表", "action": {"tag": "message", "text": "/task"}},
        {"name": "📍 当前位置", "action": {"tag": "message", "text": "/where"}},
        {"name": "🧹 清除缓存", "action": {"tag": "message", "text": "/clean"}},
        {"name": "❌ 取消", "action": {"tag": "message", "text": "/cancel"}},
    ]

    async def set_bot_menu(self, ctx: BotContext) -> bool:
        log.info(f"[{ctx.name}] set_bot_menu: 飞书暂无公开菜单 API，请在智能体后台手动配置快捷提问")
        return False

    async def send_card_to_user(self, ctx: BotContext, open_id: str, text: str,
                                title: str = "DevOps Bot", actions: list | None = None,
                                template: str = "blue", fields: list | None = None,
                                note: str | None = None, card_v2: dict | None = None) -> str:
        token = await self._ensure_token(ctx)
        if not token:
            return ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type=open_id"
        if card_v2 is not None:
            card = card_v2
        else:
            elements = to_lark_elements(text, 2000)
            if fields:
                elements.append({"tag": "div", "fields": fields})
            if actions:
                elements.append({"tag": "action", "actions": actions})
            if note:
                elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
            card = {
                "elements": elements,
                "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            }
        payload = {
            "receive_id": open_id,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                msg_id = data.get("data", {}).get("message_id", "")
                ctx.metrics.messages_sent += 1
                log.info(f"[{ctx.name}] send_card_to_user ok: msg_id={msg_id} text={text[:50]}")
                return msg_id
        except Exception as e:
            ctx.metrics.messages_failed += 1
            log.warning(f"[{ctx.name}] send_card_to_user failed: {e}")
        return ""

    async def update_card_by_token(self, ctx: BotContext, action_token: str, card: dict) -> bool:
        if not action_token:
            log.warning(f"[{ctx.name}] update_card_by_token: empty token")
            return False
        token = await self._ensure_token(ctx)
        if not token:
            return False
        session = await self._get_session()
        url = f"{FEISHU_BASE}/interactive/v1/card/update"
        payload = {"token": action_token, "card": card}
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json()
                if data.get("code", -1) == 0:
                    ctx.metrics.messages_sent += 1
                    log.info(f"[{ctx.name}] update_card_by_token ok")
                    return True
                log.warning(f"[{ctx.name}] update_card_by_token failed: code={data.get('code')} msg={data.get('msg','')[:60]}")
        except Exception as e:
            ctx.metrics.messages_failed += 1
            log.warning(f"[{ctx.name}] update_card_by_token error: {e}")
        return False

    async def send_quick_cmd_card(self, ctx: BotContext, open_id: str,
                                  chat_id: str = "") -> str:
            token = await self._ensure_token(ctx)
            if not token:
                return ""
            session = await self._get_session()
            _target = chat_id or open_id
            _id_type = "chat_id" if chat_id else "open_id"
            url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type={_id_type}"
            buttons = [
                {"tag": "button", "text": {"tag": "plain_text", "content": "📖 帮助"}, "value": {"cmd": "/help"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "🔄 新建对话"}, "value": {"cmd": "/new"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "📁 选择仓库"}, "value": {"cmd": "/repo"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "💬 选择会话"}, "value": {"cmd": "/chat"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "📋 任务列表"}, "value": {"cmd": "/task"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "📍 当前位置"}, "value": {"cmd": "/where"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "🧹 清除缓存"}, "value": {"cmd": "/clean"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "❌ 取消"}, "value": {"cmd": "/cancel"}},
            ]
            card = {
                "config": {"wide_screen_mode": True},
                "header": {"title": {"tag": "plain_text", "content": "🤖 Grape DevOps"}, "template": "blue"},
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": "欢迎使用 Grape DevOps Bot 👋\n点击下方按钮快速执行命令："}},
                    {"tag": "hr"},
                    {"tag": "action", "actions": buttons[:3]},
                    {"tag": "action", "actions": buttons[3:6]},
                    {"tag": "action", "actions": buttons[6:]},
                ],
            }
            payload = {
                "receive_id": _target,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            }
            headers = {"Authorization": f"Bearer {token}"}
            try:
                async with session.post(url, json=payload, headers=headers) as resp:
                    data = await resp.json()
                    msg_id = data.get("data", {}).get("message_id", "")
                    ctx.metrics.messages_sent += 1
                    log.info(f"[{ctx.name}] send_quick_cmd_card sent to {_id_type}:{_target[:20]}: msg_id={msg_id[:20]}")
                    return msg_id
            except Exception as e:
                ctx.metrics.messages_failed += 1
                log.warning(f"[{ctx.name}] send_quick_cmd_card failed: {e}")
            return ""

    async def update_message(self, ctx: BotContext, message_id: str, text: str) -> bool:
        token = await self._ensure_token(ctx)
        if not token:
            return False
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages/{message_id}"
        card = {
            "elements": to_lark_elements(text, 2000),
            "header": {"title": {"tag": "plain_text", "content": "DevOps Bot"}, "template": "blue"},
        }
        payload = {"content": json.dumps(card, ensure_ascii=False)}
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.patch(url, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    ctx.metrics.messages_sent += 1
                    return True
        except Exception as e:
            ctx.metrics.messages_failed += 1
            log.warning(f"[{ctx.name}] update_message failed: {e}")
        return False

    async def add_reaction(self, ctx: BotContext, message_id: str,
                           emoji_type: str = "OK") -> bool:
        token = await self._ensure_token(ctx)
        if not token:
            return False
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/messages/{message_id}/reactions"
        payload = {"reaction_type": {"emoji_type": emoji_type}}
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                return resp.status == 200
        except Exception as e:
            log.warning(f"[{ctx.name}] add_reaction failed: {e}")
        return False

    # 群/私聊类型缓存：会话类型只在「群转私聊」这类极端场景变化，陈旧 10 分钟可接受；
    # 条目上限按单进程活跃会话规模的保守取值，超出按过期时间清理，不无限增长。
    _CHAT_KIND_TTL = 600
    _CHAT_KIND_MAX = 500

    async def is_group_chat(self, ctx: BotContext, chat_id: str) -> bool:
        if not chat_id:
            return False
        now = time.time()
        hit = self._chat_kind_cache.get(chat_id)
        if hit and hit[0] > now:
            return hit[1]
        token = await self._ensure_token(ctx)
        if not token:
            return False
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/chats/{chat_id}"
        headers = {"Authorization": f"Bearer {token}"}
        is_group = False
        try:
            async with session.get(url, headers=headers) as resp:
                data = await resp.json()
            code = int(data.get("code") or 0)
            mode = str((data.get("data") or {}).get("chat_mode") or "")
            if code == 0:
                # chat_mode: group / topic / p2p；缺字段时按「能查到就是群」判
                is_group = mode != "p2p" if mode else True
                log.debug(f"[{ctx.name}] chat info {chat_id[:12]} mode={mode or '-'} → "
                          f"{'group' if is_group else 'p2p'}")
            else:
                log.debug(f"[{ctx.name}] chat info {chat_id[:12]} code={code} → 按私聊处理")
        except Exception as e:  # noqa: BLE001 - 回查失败按私聊处理，不影响命令本身
            log.warning(f"[{ctx.name}] chat info failed: {e}")
            return False
        if len(self._chat_kind_cache) > self._CHAT_KIND_MAX:
            self._chat_kind_cache = {k: v for k, v in self._chat_kind_cache.items() if v[0] > now}
        self._chat_kind_cache[chat_id] = (now + self._CHAT_KIND_TTL, is_group)
        return is_group

    async def chat_is_group(self, ctx: BotContext, chat_id: str) -> bool:
        return await self.is_group_chat(ctx, chat_id)

    async def get_chat_members(self, ctx: BotContext, chat_id: str) -> list:
        token = await self._ensure_token(ctx)
        if not token:
            return []
        session = await self._get_session()
        url = f"{FEISHU_BASE}/im/v1/chats/{chat_id}/members"
        headers = {"Authorization": f"Bearer {token}"}
        members = []
        page_token = ""
        try:
            while True:
                params = {"member_id_type": "open_id", "page_size": "100"}
                if page_token:
                    params["page_token"] = page_token
                async with session.get(url, params=params, headers=headers) as resp:
                    data = await resp.json()
                    items = data.get("data", {}).get("items", [])
                    for m in items:
                        members.append({
                            "name": m.get("name", ""),
                            "open_id": m.get("member_id", ""),
                        })
                    page_token = data.get("data", {}).get("page_token", "")
                    if not data.get("data", {}).get("has_more", False) or not page_token:
                        break
        except Exception as e:
            log.warning(f"[{ctx.name}] get_chat_members failed: {e}")
        return members

    async def sync_repo_feishu_mapping(self, ctx: BotContext, repo_key: str,
                                       chat_id: str) -> int:
        members = await self.get_chat_members(ctx, chat_id)
        if not members:
            return 0

        from src.kernel.repo_key import split_owner_repo, to_repo_key, parse_repo_key
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return 0
        repo_key = to_repo_key(repo_key)
        provider, _, _ = parse_repo_key(repo_key)

        from src.kernel.token_service import get_repo_bot_token
        api_token = get_repo_bot_token(repo_key) or ""
        if not api_token:
            log.warning(f"[{ctx.name}] sync mapping: no bot token for {repo_key}, skipping")
            # R20.9.1: token 过期时跳过 sync + 飞书群发通知卡片
            try:
                _error_code = ""
                from src.kernel.token_service import detect_and_mark_repo_token_expired
                _error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                if _error_code:
                    _msg = f"⚠️ 仓库 {repo_key} 的 Token 已过期，协作者映射同步已跳过，请重新绑定 Token"
                    await self.send_card_to_chat(ctx, chat_id, _msg, title="Token 过期通知")
            except Exception as _te:
                log.warning(f"[{ctx.name}] sync mapping: token expired notification failed: {_te}")
            return 0

        try:
            from src.domains.mgmt.public import create_provider
            collabs = create_provider(provider).list_collaborators(api_token, owner, repo)
        except Exception as e:
            log.warning(f"[{ctx.name}] sync mapping: failed to fetch collaborators for {repo_key}: {e}")
            return 0

        from src.kernel.session_manager import update_unified_user_info
        from src.kernel.repo_key import um_login_is_grape_account
        matched = 0
        for collab in collabs:
            nick = collab.get("nick_name", "") or collab.get("login", "")
            login = collab.get("username", "") or collab.get("login", "")
            if not nick or not login:
                continue
            for m in members:
                if m.get("name") == nick:
                    # D44/S66：um 写入策略按同源白名单派生（无平台名分支）：
                    # 同源平台（login=grape 账号名，存量 gitcode）写 gitcode_user 列；
                    # 异源平台（github 等及新平台）按平台 login 解析 grape 账号（uid）
                    # 后只绑飞书身份（FR-21.2 语义，gitee 等不再污染 gitcode_user）
                    if um_login_is_grape_account(provider):
                        update_unified_user_info(login, m["open_id"], nick, gitcode_nickname=nick, app_id=ctx.app_id)
                        matched += 1
                    else:
                        _uid = _resolve_uid_by_platform_login(login, provider)
                        if _uid:
                            from src.kernel.session_manager import bind_feishu_identity
                            bind_feishu_identity(_uid, m["open_id"], feishu_name=nick, app_id=ctx.app_id)
                            matched += 1
                    break
        log.info(f"[{ctx.name}] sync mapping: {repo_key} -> {matched} users matched from {len(members)} group members")
        return matched

    async def get_user_name(self, ctx: BotContext, user_id: str, user_id_type: str = "user_id") -> str:
        token = await self._ensure_token(ctx)
        if not token or not user_id:
            return ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/contact/v3/users/{user_id}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.get(url, params={"user_id_type": user_id_type}, headers=headers) as resp:
                data = await resp.json()
                return data.get("data", {}).get("user", {}).get("name", "")
        except Exception as e:
            log.warning(f"[{ctx.name}] get_user_name failed: {e}")
        return ""

    async def get_bot_open_id(self, ctx: BotContext) -> tuple[str, str]:
        token = await self._ensure_token(ctx)
        if not token:
            return "", ""
        session = await self._get_session()
        url = f"{FEISHU_BASE}/bot/v3/info"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with session.get(url, headers=headers) as resp:
                data = await resp.json()
                bot = data.get("bot") or {}
                if data.get("code") not in (0, None):
                    log.warning(f"[{ctx.name}] bot/v3/info code={data.get('code')} msg={data.get('msg')}")
                return str(bot.get("open_id") or ""), str(bot.get("user_id") or "")
        except Exception as e:   # noqa: BLE001 - 身份查询失败即降级为"未知"，不抛给调用方
            log.warning(f"[{ctx.name}] get_bot_open_id failed: {e}")
        return "", ""


def parse_ws_message(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None

    msg_type = data.get("type", "")

    if msg_type == "ping":
        return {"ws_type": "ping"}
    if msg_type == "pong":
        return {"ws_type": "pong"}

    if msg_type == "event":
        event = data.get("event", {})
        header = event.get("header", {})
        event_type = header.get("event_type", "")

        if event_type == "im.message.receive_v1":
            message = event.get("event", {}).get("message", {})
            sender = event.get("event", {}).get("sender", {})
            msg_content = message.get("content", "{}") or "{}"
            msg_type_inner = message.get("message_type", "text") or "text"

            text = ""
            if msg_type_inner == "text":
                try:
                    text = json.loads(msg_content).get("text", "")
                except json.JSONDecodeError:
                    text = msg_content
            elif msg_type_inner == "post":
                try:
                    content_data = json.loads(msg_content)
                    content_body = content_data.get("content", {})
                    if isinstance(content_body, dict):
                        for lang_data in content_body.values():
                            if isinstance(lang_data, list):
                                for paragraph in lang_data:
                                    if isinstance(paragraph, list):
                                        for segment in paragraph:
                                            if segment.get("tag") == "text":
                                                text += segment.get("text", "") + " "
                    elif isinstance(content_body, list):
                        for paragraph in content_body:
                            if isinstance(paragraph, list):
                                for segment in paragraph:
                                    if segment.get("tag") == "text":
                                        text += segment.get("text", "") + " "
                except (json.JSONDecodeError, KeyError, TypeError):
                    text = msg_content

            text = re.sub(r'@_?\w+\s*', '', text).strip()

            sender_id = ""
            sender_open_id = ""
            sender_id_obj = sender.get("sender_id", {})
            if sender_id_obj:
                sender_id = sender_id_obj.get("user_id", "") or ""
                sender_open_id = sender_id_obj.get("open_id", "") or ""

            return {
                "ws_type": "message",
                "type": "message",
                "text": text,
                "chat_id": message.get("chat_id", ""),
                "sender_id": sender_id,
                "sender_open_id": sender_open_id,
                "message_id": message.get("message_id", ""),
                "message_type": msg_type_inner,
            }

        return {"ws_type": "event", "event_type": event_type}

    return None

def _get_header(headers, key: str) -> str:
    for h in headers:
        if h.key == key:
            return h.value
    return ""

def _build_ack_frame(frame) -> bytes:
    frame.payload = json.dumps({"code": 200}).encode("utf-8")
    return frame.SerializeToString()

def _parse_card_action(event_data: dict) -> dict | None:
    header = event_data.get("header", {})
    event_type = header.get("event_type", "")
    if event_type != "card.action.trigger":
        if "action" not in event_data and "action" not in event_data.get("event", {}):
            return None
    event = event_data.get("event", {})
    action = event.get("action", event_data.get("action", {}))
    value_raw = action.get("value", "{}")
    try:
        value = json.loads(value_raw) if isinstance(value_raw, str) else (value_raw or {})
    except (json.JSONDecodeError, TypeError):
        value = {}
    # select_static 组件：选中值优先从 action.option 取（新选中值），
    # action.value 是 select 组件的当前 value 字段（初始值或上一次选中值）——
    # 第一次选中时 value 仍是旧值，option 才是真正新选的。
    _action_tag = action.get("tag", "")
    if _action_tag == "select_static" or "option" in action or "selected_option" in action:
        _opt_raw = action.get("option")
        if isinstance(_opt_raw, str):
            try:
                _opt_raw = json.loads(_opt_raw)
            except (json.JSONDecodeError, TypeError):
                _opt_raw = None
        if isinstance(_opt_raw, dict) and _opt_raw.get("cmd"):
            value = _opt_raw
        elif isinstance(action.get("selected_option"), dict):
            _sel = action["selected_option"].get("value", {})
            if isinstance(_sel, str):
                try:
                    _sel = json.loads(_sel)
                except (json.JSONDecodeError, TypeError):
                    _sel = None
            if isinstance(_sel, dict) and _sel.get("cmd"):
                value = _sel
    if not (value or {}).get("cmd"):
        for _bh in (action.get("behaviors") or []):
            if not isinstance(_bh, dict):
                continue
            _bv = _bh.get("value")
            if not (isinstance(_bv, dict) and _bv.get("cmd")):
                _bv = (_bh.get("callback") or {}).get("value", {})
            if isinstance(_bv, dict) and _bv.get("cmd"):
                value = {**value, **_bv} if isinstance(value, dict) else dict(_bv)
                break
    cmd = (value.get("cmd") or "").strip()
    if not cmd:
        log.info(f"card.action.trigger without cmd: {value_raw}")
        return None
    operator = event.get("operator", {}) or {}
    context_ = event.get("context", {}) or {}
    sender_open_id = operator.get("open_id", "") or event.get("open_id") or event_data.get("open_id") or ""
    chat_id = context_.get("open_chat_id") or event.get("open_chat_id", event.get("chat_id", "")) or ""
    msg_id = context_.get("open_message_id") or event.get("open_message_id") or ""
    return {
        "type": "message",
        "text": cmd,
        "chat_id": chat_id,
        "chat_type": "p2p",
        "sender_id": event.get("user_id") or event_data.get("user_id") or "",
        "sender_open_id": sender_open_id,
        "message_id": header.get("event_id") or msg_id,
        "_reply_id": msg_id,
        "message_type": "text",
        "_card_value": value if isinstance(value, dict) else {},
        "_action_token": str(event.get("token") or "")[:200],
    }

async def _resolve_card_chat_type(ctx, api, parsed: dict) -> dict:
    if not parsed or not parsed.get("_action_token"):
        return parsed
    if str(parsed.get("chat_type") or "") != "p2p":
        return parsed
    chat_id = str(parsed.get("chat_id") or "")
    if not chat_id:
        return parsed
    fn = getattr(api, "is_group_chat", None)
    if not callable(fn):
        return parsed
    try:
        if await fn(ctx, chat_id):
            parsed["chat_type"] = "group"
    except Exception as e:  # noqa: BLE001 - 回查失败保持旧口径（按私聊），不影响命令
        log.warning(f"[{getattr(ctx, 'name', '')}] resolve card chat_type failed: {e}")
    return parsed


def _parse_event(event_data: dict) -> dict | None:
    header = event_data.get("header", {})
    event_type = header.get("event_type", "")

    if event_type != "im.message.receive_v1":
        if event_type == "card.action.trigger" or header.get("event_type") is None:
            return _parse_card_action(event_data)
        return None

    event = event_data.get("event", {})
    message = event.get("message", {})
    sender = event.get("sender", {})
    msg_content = message.get("content", "{}") or "{}"
    msg_type = message.get("message_type", "text") or "text"

    text = ""
    image_key = ""
    file_key = ""
    if msg_type == "text":
        try:
            text = json.loads(msg_content).get("text", "")
        except json.JSONDecodeError:
            text = msg_content
    elif msg_type == "post":
        try:
            content_data = json.loads(msg_content)
            content_body = content_data.get("content", {})
            if isinstance(content_body, dict):
                for lang_data in content_body.values():
                    if isinstance(lang_data, list):
                        for paragraph in lang_data:
                            if isinstance(paragraph, list):
                                for segment in paragraph:
                                    if segment.get("tag") == "text":
                                        text += segment.get("text", "") + " "
            elif isinstance(content_body, list):
                for paragraph in content_body:
                    if isinstance(paragraph, list):
                        for segment in paragraph:
                            if segment.get("tag") == "text":
                                text += segment.get("text", "") + " "
        except (json.JSONDecodeError, KeyError, TypeError):
            text = msg_content

    elif msg_type == "image":
        try:
            img_data = json.loads(msg_content)
            image_key = img_data.get("image_key", "")
            if image_key:
                text = "[图片]"
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

    elif msg_type == "media":
        try:
            media_data = json.loads(msg_content)
            file_key = media_data.get("file_key", "")
            if file_key:
                text = "[视频]"
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

    elif msg_type == "file":
        try:
            file_data = json.loads(msg_content)
            file_key = file_data.get("file_key", "")
            if file_key:
                text = "[文件]"
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

    text = re.sub(r'@_?\w+\s*', '', text).strip()

    sender_id = ""
    sender_open_id = ""
    sender_id_obj = sender.get("sender_id", {})
    if sender_id_obj:
        sender_id = sender_id_obj.get("user_id", "") or ""
        sender_open_id = sender_id_obj.get("open_id", "") or ""

    return {
        "type": "message",
        "text": text,
        "chat_id": message.get("chat_id", ""),
        "chat_type": message.get("chat_type", ""),
        "sender_id": sender_id,
        "sender_open_id": sender_open_id,
        "message_id": message.get("message_id", ""),
        "message_type": msg_type,
        "image_key": image_key if msg_type == "image" else "",
        "file_key": file_key if msg_type in ("media", "file") else "",
    }

async def _disable_bot(app_id: str):
    try:
        with db_lock:
            c = db.cursor()
            if _fs_repo.disable_bot(c, app_id) > 0:
                db.commit()
                log.info(f"BotManager: disabled bot {app_id}")
    except Exception as e:
        log.warning(f"BotManager: disable bot {app_id} failed: {e}")

def _im_ring(instances: list, vnodes: int = 50) -> list:
    import hashlib
    ring = []
    for inst in instances:
        for _vn in range(vnodes):
            h = int(hashlib.md5(f"{inst}:{_vn}".encode()).hexdigest()[:8], 16)
            ring.append((h, inst))
    ring.sort()
    return ring

def _im_owner(ring: list, app_id: str) -> str:
    import hashlib
    if not ring:
        return ""
    h = int(hashlib.md5(app_id.encode()).hexdigest()[:8], 16)
    for hv, inst in ring:
        if hv >= h:
            return inst
    return ring[0][1]

def _lease_expiry_ts(exp: str) -> float:
    try:
        from datetime import datetime, timezone
        return datetime.strptime(exp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return 0.0

async def run_bot(ctx: BotContext, api: FeishuAsync,
                  on_message: Callable[[BotContext, dict], Awaitable[None]]):
    ctx._running = True
    delay = ctx.reconnect_delay
    cleanup_seen_msg_ids(ctx.app_id)

    async def _periodic_cleanup():
        while ctx._running:
            await asyncio.sleep(3600)
            if ctx._running:
                cleanup_seen_msg_ids(ctx.app_id)

    cleanup_task = asyncio.create_task(_periodic_cleanup(), name=f"cleanup-{ctx.name}")

    async def _periodic_seen_flush():
        # 后台批量把内存去重集的待写消息落库；热路径本身不逐条写。
        while ctx._running:
            await asyncio.sleep(SEEN_FLUSH_INTERVAL_SECS)
            if ctx._running:
                await asyncio.to_thread(flush_seen_msg_ids, ctx.app_id)

    seen_flush_task = asyncio.create_task(
        _periodic_seen_flush(), name=f"seen-flush-{ctx.name}")

    while ctx._running:
        try:
            ctx.state = BotState.CONNECTING

            ws_url, err_code = await api.get_ws_endpoint(ctx)
            if not ws_url:
                if err_code in FeishuAsync._WS_PERMANENT_ERROR_CODES:
                    log.warning(f"[{ctx.name}] permanent WS failure (code={err_code}), disabling bot")
                    try:
                        ctx.metrics.last_error = f"permanent failure: code={err_code}, bot disabled"
                        await _disable_bot(ctx.app_id)
                    except Exception:
                        pass
                    ctx.stop_reason = "ws_transport"
                    ctx._running = False
                    break
                log.warning(f"[{ctx.name}] no ws endpoint, retry in {delay:.0f}s")
                ctx.state = BotState.RECONNECTING
                await asyncio.sleep(delay)
                delay = min(delay * 2, ctx.max_reconnect_delay)
                continue

            log.info(f"[{ctx.name}] connecting to WS...")
            # ping_interval=None 禁用 websockets 协议级 ping（飞书不回协议级 pong 会触发超时断连）；
            # 保活由飞书应用层 PING/PONG 机制负责（上方收到 PING 帧回 PONG）
            _ws_ping = ctx.ws_ping_interval if ctx.ws_ping_interval > 0 else None
            async with websockets.connect(
                ws_url,
                ping_interval=_ws_ping,
                ping_timeout=(_ws_ping + 10) if _ws_ping else None,
                close_timeout=5,
            ) as ws:
                ctx._ws = ws
                ctx.state = BotState.CONNECTED
                ctx.metrics.connected_at = time.time()
                # [PITFALL 修复] 必须在 WS 连接建立时初始化 last_message_at / last_user_message_at，
                # 否则默认值 0 导致空闲超时检测立即触发（time() - 0 > 300）。
                # last_user_message_at 初始化为当前时间，给新连接 5 分钟宽限期。
                ctx.metrics.last_message_at = time.time()
                ctx.metrics.last_user_message_at = time.time()
                delay = ctx.reconnect_delay
                log.info(f"[{ctx.name}] connected")

                if ctx._lease_token:
                    try:
                        with db_lock:
                            c = db.cursor()
                            row = _fs_repo.select_lease_token(c, ctx.app_id)
                            db_token = row[0] if row else None
                        if db_token != ctx._lease_token:
                            log.warning(f"[{ctx.name}] lease lost during reconnect, disconnecting")
                            ctx.stop_reason = "lease"
                            ctx._running = False
                            break
                    except Exception as e:
                        log.warning(f"[{ctx.name}] lease check error: {e}")

                # 主动 PING 保活（lark-oapi SDK 同款机制）：每 120 秒发应用层 PING 帧，
                # 飞书收到后回 PONG 保持连接活跃。不发 PING → 飞书判定死连接 → 停止推消息。
                _ws_service_id = 0
                try:
                    _ws_service_id = int(ws_url.split("fpid=")[1].split("&")[0]) if "fpid=" in ws_url else 0
                except Exception:
                    pass

                async def _ping_keepalive():
                    while ctx._running and ws is ctx._ws:
                        try:
                            await asyncio.sleep(120)
                            if ws is not ctx._ws:
                                break
                            # 空闲超时检测：如果超过 5 分钟没收到用户消息，
                            # 说明飞书已停推事件（WS URL 过期或飞书侧降级），
                            # 主动断开触发重连获取新 URL。
                            # 用 last_user_message_at 而非 last_message_at，
                            # 因为 PING 也会更新 last_message_at 导致检测失效。
                            idle_secs = time.time() - ctx.metrics.last_user_message_at
                            if idle_secs > 300:
                                log.warning(f"[{ctx.name}] idle {idle_secs:.0f}s > 300s, forcing reconnect")
                                try:
                                    await ws.close()
                                except Exception:
                                    pass
                                break
                            ping = Frame()
                            ping.method = FrameType.CONTROL.value
                            ping.service = _ws_service_id
                            ping.SeqID = 0
                            ping.LogID = 0
                            ping.headers.add(key="type", value=MessageType.PING.value)
                            await ws.send(ping.SerializeToString())
                            log.info(f"[{ctx.name}] keepalive ping sent")
                        except asyncio.CancelledError:
                            break
                        except Exception as _pe:
                            log.warning(f"[{ctx.name}] keepalive ping failed: {_pe}")
                            break

                _ping_task = asyncio.create_task(_ping_keepalive(), name=f"ping-{ctx.name}")

                try:
                    async for raw in ws:
                        if not isinstance(raw, bytes):
                            continue

                        try:
                            frame = Frame()
                            frame.ParseFromString(raw)
                            ft = FrameType(frame.method)
                        except Exception:
                            continue

                        if ft == FrameType.CONTROL:
                            hs = frame.headers
                            type_ = _get_header(hs, "type")
                            if type_ == MessageType.PING.value:
                                try:
                                    for h in frame.headers:
                                        if h.key == "type":
                                            h.value = MessageType.PONG.value
                                    await ws.send(frame.SerializeToString())
                                except Exception as _pe:
                                    log.warning(f"[{ctx.name}] send pong failed: {_pe}")
                                ctx.metrics.last_message_at = time.time()
                            continue

                        if ft != FrameType.DATA:
                            continue

                        hs = frame.headers
                        type_ = _get_header(hs, "type")
                        if type_ not in (MessageType.EVENT.value, MessageType.CARD.value):
                            continue

                        try:
                            payload_str = frame.payload.decode("utf-8") if frame.payload else ""
                            event_data = json.loads(payload_str)
                            log.info(f"[WS] event_type={event_data.get('header',{}).get('event_type','?')} type={type_} keys={list(event_data.keys())}")
                        except Exception as e:
                            try:
                                await ws.send(_build_ack_frame(frame))
                            except Exception:
                                pass
                            continue

                        try:
                            await ws.send(_build_ack_frame(frame))
                        except Exception as e:
                            log.warning(f"[{ctx.name}] send ack failed: {e}")

                        parsed = _parse_event(event_data)
                        if not parsed or not parsed.get("text"):
                            if type_ == MessageType.CARD.value:
                                parsed = _parse_card_action(event_data)
                                if parsed and parsed.get("text"):
                                    log.info(f"[WS] card action parsed: cmd={parsed['text'][:30]}")
                            if not parsed or not parsed.get("text"):
                                continue
                        if parsed.get("_action_token"):
                            await _resolve_card_chat_type(ctx, api, parsed)

                        msg_id = parsed.get("message_id", "")
                        # 热路径只碰内存：原子查重 + 记入有界集合，落库交给后台批量 flush。
                        if msg_id and not check_and_mark_seen(ctx.app_id, msg_id):
                            continue

                        log.info(f"[{ctx.name}] received message: chat={parsed.get('chat_id','')[:20]} text={parsed.get('text','')[:50]}")
                        ctx.metrics.messages_received += 1
                        ctx.metrics.last_message_at = time.time()
                        ctx.metrics.last_user_message_at = time.time()
                        t = asyncio.create_task(
                            _safe_handle(ctx, api, on_message, parsed),
                            name=f"msg-{ctx.name}-{ctx.metrics.messages_received}",
                        )
                        ctx._handle_tasks.add(t)
                        t.add_done_callback(ctx._handle_tasks.discard)
                finally:
                    _ping_task.cancel()
                    try:
                        await _ping_task
                    except (asyncio.CancelledError, Exception):
                        pass

        except asyncio.CancelledError:
            ctx._running = False
            ctx.state = BotState.STOPPED
            ctx.stop_reason = ctx.stop_reason or "shutdown"
            log.info(f"[{ctx.name}] cancelled, stopping")
            break
        except websockets.ConnectionClosed as e:
            ctx.metrics.reconnect_count += 1
            ctx.metrics.last_error = f"ws closed: code={e.code} reason={e.reason}"
            log.warning(f"[{ctx.name}] ws closed: {e.code}, reconnect in {delay:.0f}s")
            ctx.state = BotState.RECONNECTING
            cleanup_seen_msg_ids(ctx.app_id)
            await asyncio.sleep(delay)
            delay = min(delay * 2, ctx.max_reconnect_delay)
        except Exception as e:
            ctx.metrics.reconnect_count += 1
            ctx.metrics.last_error = f"connection error: {e}"
            log.warning(f"[{ctx.name}] error: {e}, reconnect in {delay:.0f}s")
            ctx.state = BotState.RECONNECTING
            cleanup_seen_msg_ids(ctx.app_id)
            await asyncio.sleep(delay)
            delay = min(delay * 2, ctx.max_reconnect_delay)

    ctx.state = BotState.STOPPED
    _reason = ctx.stop_reason or "ws_transport"
    ctx.metrics.disconnect_reasons[_reason] = ctx.metrics.disconnect_reasons.get(_reason, 0) + 1
    ctx.stop_reason = ""
    cleanup_task.cancel()
    seen_flush_task.cancel()
    # 收尾落一次待写，避免停机丢掉内存里已记下、尚未批量落库的消息。
    await asyncio.to_thread(flush_seen_msg_ids, ctx.app_id)
    log.info(f"[{ctx.name}] stopped")

async def _safe_handle(ctx: BotContext, api: FeishuAsync,
                       on_message: Callable, parsed: dict):
    async with ctx.semaphore:
        try:
            await on_message(ctx, parsed)
        except Exception as e:
            ctx.metrics.messages_failed += 1
            ctx.metrics.last_error = f"handle error: {e}"
            log.warning(f"[{ctx.name}] message handle error: {e}")

class BotManager:

    def __init__(self, max_concurrent_per_bot: int = 10, lease_store=None):
        self._bots: dict[str, BotContext] = {}
        self._api: FeishuAsync | None = None
        self._on_message: Callable | None = None
        self._max_concurrent = max_concurrent_per_bot
        self._lease_store = lease_store
        self._held_leases: dict[str, str] = {}
        self._eligible_bots: dict[str, dict] = {}
        self._grace_deadlines: dict[str, float] = {}
        self._instance_id = (lease_store.instance_id if lease_store else "") or ""
        self._renew_fails: dict[str, int] = {}
        self._handoff_apps: set[str] = set()
        self._acquire_cooldown: dict[str, float] = {}

    @property
    def api(self) -> FeishuAsync:
        return self._api

    def set_message_handler(self, handler: Callable[[BotContext, dict], Awaitable[None]]):
        self._on_message = handler

    async def start(self):
        import asyncio
        self.loop = asyncio.get_running_loop()
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15, connect=5),
            connector=aiohttp.TCPConnector(limit=300, limit_per_host=30, keepalive_timeout=30),
        )
        self._api = FeishuAsync(session=session)

    async def stop(self):
        for ctx in self._bots.values():
            ctx._running = False
            ctx.stop_reason = "shutdown"
            if ctx._task and not ctx._task.done():
                ctx._task.cancel()

        for ctx in self._bots.values():
            if ctx._task and not ctx._task.done():
                try:
                    await asyncio.wait_for(ctx._task, timeout=30)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass

            pending = list(ctx._handle_tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        if self._api:
            await self._api.close()

        if self._lease_store and self._held_leases:
            self._lease_store.release_all(self._held_leases)
            self._held_leases.clear()

        self._grace_deadlines.clear()
        self._eligible_bots.clear()
        self._bots.clear()
        log.info("BotManager: all bots stopped")

    async def add_bot(self, app_id: str, app_secret: str,
                      bot_type: str = "chat_bot",
                      name: str = "",
                      max_concurrent: int = 0) -> BotContext:
        if self._lease_store:
            self._eligible_bots[app_id] = {
                "bot_type": bot_type,
                "app_secret": app_secret,
            }
            log.info(f"BotManager: registered bot {app_id} as IDLE (lease mode)")
            return None  # type: ignore

        if app_id in self._bots:
            log.warning(f"Bot {app_id} already exists, skip")
            return self._bots[app_id]

        ctx = BotContext(
            app_id=app_id,
            app_secret=app_secret,
            bot_type=bot_type,
            name=name,
            max_concurrent=max_concurrent or self._max_concurrent,
        )
        self._bots[app_id] = ctx

        if self._on_message:
            ctx._task = asyncio.create_task(
                run_bot(ctx, self._api, self._on_message),
                name=f"bot-{ctx.name}",
            )
            log.info(f"BotManager: started bot {ctx.name}")

        return ctx

    async def remove_bot(self, app_id: str, reason: str = ""):
        self._handoff_apps.discard(app_id)
        ctx = self._bots.pop(app_id, None)
        if self._lease_store:
            token = self._held_leases.pop(app_id, "")
            if token:
                self._lease_store.release(app_id, token)
            self._eligible_bots.pop(app_id, None)
        if not ctx:
            return
        ctx._running = False
        ctx.stop_reason = reason or "shutdown"
        if ctx._task and not ctx._task.done():
            ctx._task.cancel()
            try:
                await ctx._task
            except asyncio.CancelledError:
                pass
        log.info(f"BotManager: removed bot {ctx.name}")

    async def load_from_db(self):
        # 1) chat_bot：用户级配置优先

        bots: dict[str, str] = {}
        secrets: dict[str, str] = {}

        with db_lock:
            c = db.cursor()
            try:
                for cid, csec in _fs_repo.select_user_chat_bot_secrets(c):
                    if cid and cid not in bots:
                        bots[cid] = "chat_bot"
                        secrets[cid] = csec or ""
            except Exception:
                pass

        # 2) global_im_bot_config 登记表（chat 兜底 + vod 全部）
        with db_lock:
            c = db.cursor()
            rows = _fs_repo.select_active_bot_configs(c)

        for bot_app_id, bot_type in rows:
            if not bot_app_id:
                continue
            if bot_type == "chat_bot":
                if bot_app_id in bots:
                # 兜底：从用户级配置补 secret
                    continue
                with db_lock:
                    c2 = db.cursor()
                    srow = _fs_repo.select_chat_bot_secret(c2, bot_app_id)
                if srow and srow[0]:
                    bots[bot_app_id] = "chat_bot"
                    secrets[bot_app_id] = srow[0]
            else:
                with db_lock:
                    c2 = db.cursor()
                    srow = _fs_repo.select_devops_bot_secret(c2, bot_app_id)
                if srow and srow[0]:
                    bots[bot_app_id] = bot_type
                    secrets[bot_app_id] = srow[0]

        for bot_app_id, bot_type in bots.items():
            with db_lock:
                c = db.cursor()
                if not _fs_repo.select_bot_config(c, bot_app_id):
                    _fs_repo.insert_bot_config(c, bot_app_id, bot_type)
                    db.commit()

        if self._lease_store:
            self._eligible_bots.clear()
            for bot_app_id, bot_type in bots.items():
                self._eligible_bots[bot_app_id] = {
                    "bot_type": bot_type,
                    "app_secret": secrets.get(bot_app_id, ""),
                }
            log.info(f"BotManager: loaded {len(self._eligible_bots)} eligible bot(s) (lease mode, IDLE)")
            return

        added = 0
        for bot_app_id, bot_type in bots.items():
            if bot_app_id in self._bots:
                continue
            if not secrets.get(bot_app_id):
                continue
            await self.add_bot(bot_app_id, secrets[bot_app_id], bot_type)
            added += 1

        log.info(f"BotManager: loaded {added} bot(s) from DB, total={len(self._bots)}")

    async def lease_sweep_loop(self):
        if not self._lease_store:
            return
        lease_store = self._lease_store
        import time as _time
        import socket as _socket
        from src.kernel.config import (
            BOT_LEASE_SWEEP_INTERVAL, BOT_LEASE_RENEW_INTERVAL, BOT_LEASE_GRACE,
            BOT_LEASE_RENEW_FAIL_THRESHOLD, IM_LEASE_STICKY, IM_INSTANCE_TIMEOUT,
            IM_STEAL_AFTER, IM_ACQUIRE_COOLDOWN, IM_HASH_VNODES,
        )

        sweep_count = 0
        while True:
            try:
                if lease_store._disabled:
                    log.warning("[lease] lease disabled (migration may have failed), falling back to legacy mode")
                    self._lease_store = None
                    await self.load_from_db()
                    return

                sweep_count += 1
                # 0. 实例心跳 + 环（owner 归属真值）
                try:
                    lease_store.heartbeat(_socket.gethostname())
                except Exception as e:
                    log.warning(f"[lease] heartbeat failed: {e}")
                actives = lease_store.list_active_instances(IM_INSTANCE_TIMEOUT) if IM_LEASE_STICKY else []
                ring = _im_ring(actives, IM_HASH_VNODES) if actives else []

                cursor = ""
                while True:
                    candidates = lease_store.list_expired_or_unheld(cursor=cursor, limit=500)
                    if not candidates:
                        break
                    for bot_info in candidates:
                        app_id = bot_info["bot_app_id"]
                        if app_id not in self._eligible_bots:
                            continue
                        if app_id in self._bots:
                        # 空环（心跳表缺失/心跳失败）→ 退化为旧"先到先得"，避免 IM 整体不连
                            continue
                        if IM_LEASE_STICKY and ring and _im_owner(ring, app_id) != self._instance_id:
                            continue
                        if self._acquire_cooldown.get(app_id, 0.0) > _time.monotonic():
                            continue
                        token = lease_store.try_acquire(app_id,
                                                        steal_after=IM_STEAL_AFTER,
                                                        instance_timeout=IM_INSTANCE_TIMEOUT)
                        if token:
                            self._held_leases[app_id] = token
                            eligible = self._eligible_bots[app_id]
                            try:
                                ctx = BotContext(
                                    app_id=app_id,
                                    app_secret=eligible["app_secret"],
                                    bot_type=eligible["bot_type"],
                                    max_concurrent=self._max_concurrent,
                                )
                                ctx._lease_token = token
                                self._bots[app_id] = ctx
                                if self._on_message and self._api:
                                    ctx._task = asyncio.create_task(
                                        run_bot(ctx, self._api, self._on_message),
                                        name=f"bot-{ctx.name}",
                                    )
                                    log.info(f"[lease] bot {ctx.name} connected after acquiring lease")
                            except Exception as e:
                                # 连接失败：释放 lease + 冷却，避免循环抢占
                                log.warning(f"[lease] bot {app_id} connect failed: {e}, releasing lease")
                                lease_store.release(app_id, token)
                                self._held_leases.pop(app_id, None)
                                self._bots.pop(app_id, None)
                                self._acquire_cooldown[app_id] = _time.monotonic() + IM_ACQUIRE_COOLDOWN
                                self._renew_fails.pop(app_id, None)
                                self._grace_deadlines.pop(app_id, None)
                    cursor = candidates[-1]["bot_app_id"]
                    if len(candidates) < 500:
                        break

                # 1.5 环迁移 → 优雅让渡：不属于本实例的 bot 标记为不再续约（仍在线，随 lease 过期释放）
                if IM_LEASE_STICKY and ring:
                    for app_id in list(self._held_leases.keys()):
                        if _im_owner(ring, app_id) != self._instance_id:
                            self._handoff_apps.add(app_id)
                        else:
                            self._handoff_apps.discard(app_id)

                _renew_div = max(1, BOT_LEASE_RENEW_INTERVAL // BOT_LEASE_SWEEP_INTERVAL)
                if self._held_leases and sweep_count % _renew_div == 0:
                    to_renew = {a: t for a, t in self._held_leases.items() if a not in self._handoff_apps}
                    renew_results = lease_store.batch_renew(to_renew) if to_renew else {}
                    now = _time.time()
                    for app_id, success in renew_results.items():
                        if success:
                            self._renew_fails.pop(app_id, None)
                            self._grace_deadlines.pop(app_id, None)
                            continue
                        # 失败：单条重试一次（瞬时 DB 竞争）
                        token = self._held_leases.get(app_id, "")
                        retry_ok = False
                        if token:
                            try:
                                retry_ok = bool(lease_store.renew(app_id, token))
                            except Exception:
                                retry_ok = False
                        if retry_ok:
                            log.info(f"[lease] bot {app_id} renew retry succeeded (was transient)")
                            self._renew_fails.pop(app_id, None)
                            self._grace_deadlines.pop(app_id, None)
                            continue
                        # 连续失败达到阈值才进宽限期（抗瞬时抖动）
                        _fails = self._renew_fails.get(app_id, 0) + 1
                        self._renew_fails[app_id] = _fails
                        if _fails >= BOT_LEASE_RENEW_FAIL_THRESHOLD and app_id not in self._grace_deadlines:
                            self._grace_deadlines[app_id] = now + BOT_LEASE_GRACE
                            log.info(f"[lease] bot {app_id} renew failed x{_fails}, "
                                     f"grace period {BOT_LEASE_GRACE}s started")
                        else:
                            log.info(f"[lease] bot {app_id} renew failed x{_fails}/{BOT_LEASE_RENEW_FAIL_THRESHOLD}")

                # 2a. handoff：lease 已过期且 owner 已不是本实例 → 本地释放（优雅让渡，不强制断开前有横差）
                if self._handoff_apps:
                    now_ts = _time.time()
                    for app_id in list(self._handoff_apps):
                        try:
                            info = lease_store.lease_owner_info(app_id)
                            exp = (info.get("expires_at") or "").strip()
                            if info.get("owner") != self._instance_id and exp and _lease_expiry_ts(exp) <= now_ts:
                                self._handoff_apps.discard(app_id)
                                token = self._held_leases.pop(app_id, "")
                                if token:
                                    lease_store.release(app_id, token)
                                self._grace_deadlines.pop(app_id, None)
                                self._renew_fails.pop(app_id, None)
                                if app_id in self._bots:
                                    await self.remove_bot(app_id, reason="handoff")
                        except Exception as e:
                            log.warning(f"[lease] handoff check {app_id} error: {e}")

                if self._grace_deadlines:
                    now = _time.time()
                    expired_grace = [aid for aid, dl in self._grace_deadlines.items() if now >= dl]
                    for app_id in expired_grace:
                        log.info(f"[lease] bot {app_id} grace period expired, disconnecting")
                        self._handoff_apps.discard(app_id)
                        token = self._held_leases.pop(app_id, "")
                        if token:
                            lease_store.release(app_id, token)
                        self._grace_deadlines.pop(app_id, None)
                        if app_id in self._bots:
                            await self.remove_bot(app_id, reason="lease")

                # 3. 检查 is_active=0 的 bot → 断开 + 释放 lease（问题 K）
                if self._held_leases:
                    inactive = lease_store.check_inactive_bots(self._held_leases)
                    for app_id in inactive:
                        log.info(f"[lease] bot {app_id} is_active=0, disconnecting")
                        self._handoff_apps.discard(app_id)
                        token = self._held_leases.pop(app_id, "")
                        if token:
                            lease_store.release(app_id, token)
                        if app_id in self._bots:
                            await self.remove_bot(app_id, reason="lease")

                if sweep_count % (300 // BOT_LEASE_SWEEP_INTERVAL) == 0:
                    try:
                        await self.load_from_db()
                    except Exception as e:
                        log.warning(f"[lease] reload eligible bots failed: {e}")

            except Exception as e:
                log.error(f"[lease] sweep error: {e}")
            await asyncio.sleep(BOT_LEASE_SWEEP_INTERVAL)

    def get_bot(self, app_id: str) -> BotContext | None:
        return self._bots.get(app_id)

    def get_all_bots(self) -> dict[str, BotContext]:
        return dict(self._bots)

    def health_check(self) -> dict:
        total = len(self._bots)
        connected = sum(1 for b in self._bots.values() if b.is_connected)
        total_received = sum(b.metrics.messages_received for b in self._bots.values())
        total_sent = sum(b.metrics.messages_sent for b in self._bots.values())
        total_failed = sum(b.metrics.messages_failed for b in self._bots.values())
        total_unreachable = sum(b.metrics.messages_unreachable for b in self._bots.values())
        unreachable = {app_id: dict(b.metrics.unreachable_targets)
                       for app_id, b in self._bots.items() if b.metrics.unreachable_targets}
        lease_status = {}
        if self._lease_store and self._bots:
            lease_status = self._lease_store.get_lease_status(list(self._bots.keys()))
        flap = {"lease": 0, "ws_transport": 0, "shutdown": 0}
        total_recon = 0
        for b in self._bots.values():
            total_recon += b.metrics.reconnect_count
            for reason, cnt in (b.metrics.disconnect_reasons or {}).items():
                flap[reason] = flap.get(reason, 0) + cnt
        return {
            "total_bots": total,
            "connected": connected,
            "disconnected": total - connected,
            "total_messages_received": total_received,
            "total_messages_sent": total_sent,
            "total_messages_failed": total_failed,
            "total_messages_unreachable": total_unreachable,
            "unreachable_targets": unreachable,
            "total_reconnects": total_recon,
            "flap_by_cause": flap,
            "bots": {app_id: ctx.to_dict() for app_id, ctx in self._bots.items()},
            "lease": lease_status,
        }

"""纯异步飞书多Bot连接管理器 — 支持100+Bot单进程隔离运行

架构:
  BotContext  — 单Bot完整隔离上下文（token缓存/并发槽/指标/WS连接）
  FeishuAsync — aiohttp 飞书API客户端（token/消息发送/WS端点获取）

注：旧 `BotManager`（编排启动/停止/健康检查/热加载 + 自建 WS 帧泵）已于 2026-11-10
（A2 M1/M2）下线；收发出站改由新引擎 FeishuChannel + Replier 承担，本模块只保留
BotContext / FeishuAsync 两件基础设施。

传输层使用 aiohttp + websockets 直连飞书 Connections OpenAPI；
WS 协议帧解析复用 lark-oapi 的 protobuf 定义（Frame / FrameType / MessageType）。
"""
