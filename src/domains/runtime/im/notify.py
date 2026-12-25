from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Iterable, Optional

from src.kernel.issue_ident import native_issue_number, is_actionable_issue_number
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("runtime")

# Issue #3510：user id 归一内核唯一入口（UUID 账号原样保留）
from src.kernel.user_ids import norm_uid

log = logging.getLogger(__name__)

# outbox payload 的统一键集（入队与消费重建卡片共用一份口径——QA #1314 S5 data clump）
RETRY = 2
_RETRY_BACKOFF = 0.4
_DEDUPE_TTL = 90.0
_PENDING_TTL = 1800.0

_PAYLOAD_KEYS = ("kind", "text", "repo_key", "issue_number", "conv_id", "user_id", "note",
                 "issue_title", "pr_titles", "event_url", "card_fields", "attempt",
                 "stage", "stalled_minutes", "reason", "question_text", "retry_url")

_DEDUPE: dict[str, float] = {}
_STATS: dict[str, int] = {
    "attempted": 0,
    "channels": 0,
    "sent_ok": 0,
    "sent_failed": 0,
    "skipped_offline": 0,
    "skipped_no_binding": 0,
    "skipped_pref_off": 0,
    "degraded_text": 0,
    "deduped": 0,
    "queued": 0,
    "channel_paused": 0,
}


def stats() -> dict:
    return dict(_STATS)


def _bump(key: str, n: int = 1) -> None:
    _STATS[key] = _STATS.get(key, 0) + n


def _reset_for_tests() -> None:
    _DEDUPE.clear()
    for k in _STATS:
        _STATS[k] = 0


def pref_denied(user_id: int | str, repo_key: str, kind: str) -> bool:
    from src.domains.runtime.im import notify_pref

    allowed, layer = notify_pref.allow(user_id, repo_key, kind)
    if allowed:
        return False
    _bump("skipped_pref_off")
    log.info("[im-notify] skipped_pref_off uid=%s repo_key=%s kind=%s layer=%s",
             user_id, repo_key, kind, layer)
    return True


def pref_denied_many(entries: list[tuple[int | str, str, str]]) -> list[bool]:
    from src.domains.runtime.im import notify_pref

    decisions = notify_pref.decide_many(entries)
    out: list[bool] = []
    for (user_id, repo_key, kind), (allowed, layer) in zip(entries, decisions):
        if allowed:
            out.append(False)
            continue
        _bump("skipped_pref_off")
        log.info("[im-notify] skipped_pref_off uid=%s repo_key=%s kind=%s layer=%s",
                 user_id, repo_key, kind, layer)
        out.append(True)
    return out



_KIND_META = {
    "task": ("📋 信息知会", None),
    "awaiting": ("❓ 需求待澄清", None),
    "pending_review": ("🔎 需求待审核", None),
    "done": ("✅ 任务已完成", None),
    "error": ("⚠️ 任务失败", None),
    "handoff_alert": ("⚠️ 任务异常，需要人为确认", None),
    "pipeline_failed": ("⚠️ 流水线节点失败", None),
    # Issue #5453：流水线停滞（completed 未交接 / 有提问未进待澄清 / 运行中静默）。
    "stalled": ("⏳ 流水线停滞", None),
    "runtime_stalled": ("⏳ 流水线停滞", None),
    "runtime_blocked": ("⛔ 流水线阻塞", None),
    # Issue #6662：渠道持续不可用时通知归属人重新绑定，避免告警只落日志。
    "channel_unavailable": ("📵 渠道不可用，需重新绑定", None),
}

# Issue #5453：渠道 MRU 优选与「降级注明」只服务停滞类通知，避免扩散到全 kind。
_STALL_KINDS = frozenset({"stalled", "runtime_stalled", "runtime_blocked"})


def task_chat_url(repo_key: str, conv_id: str) -> str:
    try:
        from src.kernel.repo_key import split_owner_repo

        if not repo_key or not conv_id:
            return ""
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return ""
        from src.domains.runtime.handoff_guard import _public_base

        base = _public_base()
        if not base:
            return ""
        return f"{base}/app/{owner}/{repo}/#chat/{conv_id}"
    except Exception:
        return ""


def task_conv_url(repo_key: str, issue_number) -> str:
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.kernel.issue_ident import native_issue_number

        n = native_issue_number(issue_number or 0)
        if not repo_key or not n:
            return ""
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return ""
        from src.domains.runtime.handoff_guard import _public_base

        base = _public_base()
        if not base:
            return ""
        return f"{base}/app/{owner}/{repo}/#tasks/{n}"
    except Exception:
        return ""


def issue_url(repo_key: str, issue_number: int) -> str:
        # P1-12：host/路径段按平台卡方言派生（kernel.repo_key.issue_web_url 单源），
        # 不再二分 github/gitlab/其余 gitcode —— gitee 仓此前会指向 gitcode.com。
    try:
        from src.kernel.repo_key import issue_web_url
        n = native_issue_number(issue_number or 0)
        if not repo_key or not is_actionable_issue_number(issue_number):
            return ""
        return issue_web_url(repo_key, n)
    except Exception:
        return ""


# 卡片里最多列几条 PR：采集上限与展示上限共用这一个值（多存一条也无处显示）
PR_TITLE_FIELDS_MAX = 2

# 卡片字段截断长度：飞书 fields 区一行约 30 个汉字，60 字符可容两行且不至于把卡片撑高
_CARD_FIELD_CLIP = 60


def _clip(v: Any, n: int = _CARD_FIELD_CLIP) -> str:
    s = str(v or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def build_card(kind: str, *, text: str, repo_key: str = "", issue_number: int = 0,
               conv_id: str = "", note: str = "", numbered: bool = False,
               issue_title: str = "", pr_titles: Iterable[str] | None = None,
               event_url: str = "", card_fields: Iterable | None = None,
               attempt: int = 0, stage: str = "", stalled_minutes: float = 0,
               reason: str = "", question_text: str = "", retry_url: str = "") -> Any:
    from src.domains.runtime.im.channel.card import (
        Action, ButtonStyle, Card, Tone, fields_block, row_block, select_block,
        text_block,
    )

    title = _KIND_META.get(kind, ("📢 通知", None))[0]
    if kind == "handoff_alert":
        # 交接异常：标题直接写「哪条需求、什么状态」，别用模板口号占掉第一眼
        _full = ""
        try:
            from src.kernel.repo_key import from_repo_key
            _full = from_repo_key(repo_key) or repo_key
        except Exception:  # noqa: BLE001 - 只影响标题展示
            _full = repo_key
        from src.domains.runtime.handoff_guard import ESCALATE_AT as _esc
        _times = int(attempt or 0) or _esc
        title = (f"⚠️ {_full} #{issue_number} 连续 {_times} 次未交接" if _full
                 else f"⚠️ 连续 {_times} 次未交接 · #{issue_number}")
    elif issue_number:
        title = f"{title} · #{issue_number}"

    blocks: list = []
    if text:
        blocks.append(text_block(text))

    pairs: list[tuple[str, str]] = []
    if repo_key:
        try:
            from src.kernel.repo_key import from_repo_key
            pairs.append(("📦 仓库", from_repo_key(repo_key) or "—"))
        except Exception:
            pairs.append(("📦 仓库", repo_key))
    if issue_number:
        pairs.append(("🎯 Issue", f"#{issue_number}"))
    if _clip(issue_title):
        pairs.append(("📝 标题", _clip(issue_title)))
    for _pt in list(pr_titles or [])[:PR_TITLE_FIELDS_MAX]:
        if _clip(_pt):
            pairs.append(("🔀 PR", _clip(_pt)))
    # handoff_alert 的业务字段（仓库/Issue/节点/下一棒/连续次数/建议下一步）由告警侧
    # 组装后透传：卡片层不硬编码交接语义，outbox 重投与同步入队共用同一份字段。
    for _f in (card_fields or []):
        try:
            _k, _v = _f
        except (TypeError, ValueError):
            continue
        _k, _v = _clip(_k, 30), _clip(_v)
        if _k and _v and all(_k != k for k, _ in pairs):
            pairs.append((_k, _v))
    if _clip(stage):
        pairs.append(("🧭 阶段", _clip(stage)))
    if stalled_minutes and float(stalled_minutes) > 0:
        pairs.append(("⏱ 停滞时长", f"{int(round(float(stalled_minutes)))} 分钟"))
    if _clip(reason):
        pairs.append(("❗ 原因", _clip(reason)))
    if _clip(question_text, 200):
        pairs.append(("❓ 问题原文", _clip(question_text, 200)))
    if pairs:
        blocks.append(fields_block(*pairs))

    open_action = None
    if kind in ("awaiting", "pending_review", "task") and conv_id:
        # 按钮/编号按 kind 分流（Issue #6139 用户裁定，2026-12-07 二次修正）：
        # · awaiting / pending_review —— 「进入会话」PRIMARY 主按钮：点击直达 Chat 视图
        #   并选中该需求会话（澄清/审核的交流现场，不是任务详情页）；
        # · task —— 知会场景保留同款会话入口（DEFAULT 次级）；
        # · error / handoff_alert —— 不出会话按钮（见下方 #tasks 深链）。
        # URL 形态 #chat/<conv_id>：conv_id 为 UUID，无 / 与 :，hash 路由
        # encodeURIComponent/decodeURIComponent 往返安全；ChatView.openConvId
        # 原生支持 conv_id 直连。不用 issue:N:repo 形态（含 / 会被 hash 拆断）。
        _chat_url = ""
        try:
            _chat_url = task_chat_url(repo_key, conv_id)
        except Exception:
            _chat_url = ""
        _prim = kind in ("awaiting", "pending_review")
        open_action = Action(
            id="task-open", label="💬 进入会话",
            style=ButtonStyle.PRIMARY if _prim else ButtonStyle.DEFAULT,
            url=_chat_url,
            params=({} if _chat_url else {"repo_key": repo_key,
                       "issue_number": f"#{issue_number}" if issue_number else "",
                       "conv_id": conv_id}),
        )
        blocks.append(row_block(open_action))
        if numbered:
            # 仅文本降级版带编号选项：无按钮渠道会渲染成「1. 进入会话 · 回复数字选择」
            blocks.append(select_block("回复数字处理", [open_action]))

    url = issue_url(repo_key, issue_number)
    _detail_first = kind in ("error", "handoff_alert")
    if url and not _detail_first:
        blocks.append(row_block(Action(id="open-issue", label="🔗 查看 Issue", url=url)))
    if _detail_first:
        # 事件详情页深链（error/handoff_alert 主按钮，用户裁定 2026-12-08）：
        # 失败原因与重派入口都在事件详情页（失败详情卡片 + 重新派发确认框），
        # 比需求详情页更贴近排障动作。seq 从 payload 不可得时回退需求详情页。
        _tasks_url = ""
        try:
            _tasks_url = task_conv_url(repo_key, issue_number)
        except Exception:
            _tasks_url = ""
        if event_url:
            blocks.append(row_block(Action(id="open-event", label="🔎 查看事件详情",
                                           style=ButtonStyle.PRIMARY, url=event_url)))
        elif _tasks_url:
            blocks.append(row_block(Action(id="open-tasks", label="📋 查看需求详情",
                                           style=ButtonStyle.PRIMARY, url=_tasks_url)))
    if event_url and not _detail_first:
        # 非 error/handoff kind 的事件链接（如有）保持次级
        blocks.append(row_block(Action(id="open-event", label="🔎 查看事件详情",
                                       style=ButtonStyle.DEFAULT,
                                       url=event_url)))
        if numbered:
            blocks.append(text_block(f"🔎 事件详情：{event_url}"))
    if retry_url:
        blocks.append(row_block(Action(id="retry-stage", label="🔁 重派本阶段",
                                       style=ButtonStyle.PRIMARY, url=retry_url)))
        if numbered:
            blocks.append(text_block(f"🔁 重派本阶段：{retry_url}"))

    tone = {"awaiting": Tone.WARNING, "pending_review": Tone.WARNING,
            "done": Tone.SUCCESS, "error": Tone.DANGER, "handoff_alert": Tone.DANGER,
            "pipeline_failed": Tone.DANGER, "stalled": Tone.WARNING,
            "runtime_stalled": Tone.WARNING, "runtime_blocked": Tone.WARNING,
            "channel_unavailable": Tone.DANGER}.get(
                kind, Tone.INFO)
    return Card(title=title, tone=tone, blocks=tuple(blocks), hint=note or "")


def build_cards_from_payload(payload: dict) -> tuple:
    payload = payload or {}
    text = str(payload.get("text", ""))
    repo_key = str(payload.get("repo_key", ""))
    issue_number = native_issue_number(payload.get("issue_number") or 0)
    conv_id = str(payload.get("conv_id", ""))
    note = str(payload.get("note", ""))
    kind = str(payload.get("kind", "task"))
    issue_title = str(payload.get("issue_title", "") or "")
    pr_titles = [str(x) for x in (payload.get("pr_titles") or []) if str(x or "").strip()]
    event_url = str(payload.get("event_url", "") or "")
    card_fields = _norm_card_fields(payload.get("card_fields"))
    try:
        attempt = int(payload.get("attempt") or 0)
    except (TypeError, ValueError):
        attempt = 0
    stage = str(payload.get("stage", "") or "")
    try:
        stalled_minutes = float(payload.get("stalled_minutes") or 0)
    except (TypeError, ValueError):
        stalled_minutes = 0.0
    reason = str(payload.get("reason", "") or "")
    question_text = str(payload.get("question_text", "") or "")
    retry_url = str(payload.get("retry_url", "") or "")
    card = build_card(kind, text=text, repo_key=repo_key, issue_number=issue_number,
                      conv_id=conv_id, note=note, issue_title=issue_title,
                      pr_titles=pr_titles, event_url=event_url,
                      card_fields=card_fields, attempt=attempt, stage=stage,
                      stalled_minutes=stalled_minutes, reason=reason,
                      question_text=question_text, retry_url=retry_url)
    text_card = build_card(kind, text=text, repo_key=repo_key, issue_number=issue_number,
                           conv_id=conv_id, note=note, numbered=True,
                           issue_title=issue_title, pr_titles=pr_titles, event_url=event_url,
                           card_fields=card_fields, attempt=attempt, stage=stage,
                           stalled_minutes=stalled_minutes, reason=reason,
                           question_text=question_text, retry_url=retry_url)
    return card, text_card


# ---------------------------------------------------------------- 目标解析
#
# 两张表（渠道安装 / 会话绑定）归 mgmt：SQL 只在 mgmt public 留一份，读口走任意拓扑原语
# （自有 DSN → mgmt 连接；单库 / 测试拓扑 → 调用方游标）。此前直接在这条 IM 句柄上发 SQL
# ——它是**钉在 runtime 库**的连接，三库拓扑下 1146 被本模块的 except 吞成「该用户没有
# 可通知渠道」，扇出静默停摆（不是能看见的报错）。
#
# 为什么仍要拿一条 IM 连接：单库 / 测试拓扑下「进程库」就是 mgmt 库，而 DEVOPS_DB_PATH
# 是**调用期**才定的（测试按用例换库、进程启动后才改 env）；`*_any` 回落的是 import 期
# 绑定的进程主库，只能用调用方游标把「当前这条库」交给 owner 域。自有 DSN 拓扑下
# `_owner_cursor` 会忽略这个游标、改走 mgmt 连接 —— 三库修复正是那一跳。


@contextmanager
def _db_cursor():
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    conn = _connect(default_db_path())
    try:
        yield conn.cursor()
    finally:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"src/domains/runtime/im/notify.py cursor close skipped: {_e}")


def active_targets(user_id: int | str) -> list[dict]:
    from src.domains.mgmt import public as mgmt_public
    out: list[dict] = []
    seen: set[str] = set()
    try:
        with _db_cursor() as _cur:
            rows = mgmt_public.installation_user_active_rows_any(user_id, cursor=_cur)
    except Exception as e:
        log.warning("[im-notify] list installations failed user=%s: %s", user_id, e)
        return out
    for inst_id, ctype, _raw in rows or []:
        ct = str(ctype or "").strip().lower()
        if not ct or ct in seen:
            continue
        seen.add(ct)
        out.append({"installation_id": str(inst_id), "channel_type": ct})
    return out


def p2p_chat_id(installation_id: str) -> str:
    from src.domains.mgmt import public as mgmt_public
    try:
        with _db_cursor() as _cur:
            rows = mgmt_public.installation_p2p_chat_ids_any(installation_id, cursor=_cur)
    except Exception as e:
        log.warning("[im-notify] read binding failed inst=%s: %s", installation_id, e)
        return ""
    plain = ""
    for (cid,) in rows or []:
        cid = str(cid or "")
        if not cid:
            continue
        if "#" not in cid:
            return cid
        plain = plain or cid
    return plain


# 运行中 ASGI app 引用（lifespan 里登记，进程关闭时置空；resolve_engine 兜底用）。
# 异步函数（无 app 时返回 None），由入口模块 set_running_app 注册。
_running_asgi_app = None


def set_running_app(app) -> None:
    global _running_asgi_app
    _running_asgi_app = app


def resolve_engine():
    from src.domains.runtime.im import engine_wiring
    eng = engine_wiring.get_current_engine()
    if eng is not None:
        return eng
    try:
        from src.api import grape_server as _gs
        eng = getattr(_gs, "im_engine", None)
        if eng is not None:
            return eng
    except Exception as _e:
        log.debug(f"src/domains/runtime/im/notify.py best-effort skipped: {_e}")
    try:
        app = _running_asgi_app
        if app is not None:
            eng = getattr(getattr(app, "state", None), "im_engine", None)
            if eng is not None:
                return eng
    except Exception as _e:
        log.debug(f"src/domains/runtime/im/notify.py best-effort skipped: {_e}")
    global _ENGINE_WARNED
    if not _ENGINE_WARNED:
        _ENGINE_WARNED = True
        log.warning("[im-notify] no IM engine available in this process "
                    "(engine_wiring/grape_server/app.state all empty)")
    return None


_ENGINE_WARNED = False


def _engine():
    return resolve_engine()


def _issue_owner(repo_key: str, issue_number: "int | str") -> tuple[int | str, str, str]:
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT user_id, COALESCE(conversation_id,''), COALESCE(title,'') "
                "FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, native_issue_number(issue_number))).fetchone()
        if not row:
            return 0, "", ""
        return norm_uid(row[0] or 0), str(row[1] or ""), str(row[2] or "")
    except Exception as e:
        log.warning("[im-notify] resolve issue owner failed %s#%s: %s", repo_key, issue_number, e)
        return 0, "", ""



def _register_numbered_reply(chat_id: str, conv_id: str, repo_key: str, issue_number: int) -> None:
    if not conv_id:
        return
    try:
        from src.domains.runtime.im import handler_async as h
        payload = {
            "action": "chat",
            "items": [{"id": conv_id, "title": f"Issue #{issue_number}" if issue_number else "任务会话",
                       "repo_key": repo_key, "conv_type": "task"}],
            "page": 1,
        }
        h._set_pending_selection(chat_id, payload)
        payload["expires"] = time.time() + _PENDING_TTL
    except Exception as e:
        log.info("[im-notify] pending selection register skipped: %s", e)


def _render(channel, channel_type: str, card, text_card=None) -> tuple[Any, bool]:
    from src.domains.runtime.im.channel.capability import Capability
    from src.domains.runtime.im.channel.message import OutboundMessage
    from src.domains.runtime.im.channel.card import render_text

    caps = Capability.TEXT
    try:
        caps = channel.capabilities()
    except Exception as _e:
        log.debug(f"src/domains/runtime/im/notify.py best-effort skipped: {_e}")
    if (caps & Capability.RICH_CARD):
        try:
            from src.domains.runtime.im.engine_wiring import _card_renderer_for
            renderer = _card_renderer_for(channel_type)
            if renderer is not None:
                payload = renderer.render(card).payload
                if isinstance(payload, dict):
                    return OutboundMessage(chat_id="", text="",
                                           metadata={"raw_card": payload, "kind": "raw_card"}), False
        except Exception as e:
            log.warning("[im-notify] render failed type=%s: %s", channel_type, e)
    return OutboundMessage(chat_id="", text=render_text(text_card or card)), True


async def _deliver(engine, target: dict, chat_id: str, card,
                   text_card=None) -> tuple[bool, bool, str]:
    health = getattr(engine, "health_tracker", None) if engine is not None else None
    if health is not None:
        try:
            if await asyncio.to_thread(health.is_paused,
                                       str(target.get("installation_id") or "")):
                return False, False, "channel_paused"
        except Exception as e:
            log.debug("[im-notify] health check skipped: %s", e)
    sup = getattr(engine, "supervisor", None)
    entry = getattr(sup, "_channels", {}).get(target["installation_id"]) if sup else None
    if not entry:
        return False, False, "offline"
    channel = entry[0]
    out, degraded = _render(channel, target["channel_type"], card, text_card)
    out.chat_id = chat_id
    reason = ""
    for attempt in range(1, RETRY + 1):
        try:
            res = await channel.send(out)
            if res is not None and getattr(res, "ok", False):
                return True, degraded, ""
            reason = str(getattr(res, "error", "") or "send_failed")
        except Exception as e:
            reason = repr(e)[:200]
        if attempt < RETRY:
            await asyncio.sleep(_RETRY_BACKOFF * attempt)
    return False, degraded, reason


def _norm_card_fields(fields) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in (fields or []):
        try:
            k, v = item
        except (TypeError, ValueError):
            continue
        k, v = str(k or "").strip(), str(v or "").strip()
        if k and v:
            out.append((k, v))
    return out


def _make_payload(kind: str, text: str, repo_key: str, issue_number: int,
                  conv_id: str, uid: int | str, note: str,
                  issue_title: str = "", pr_titles: Iterable[str] | None = None,
                  event_url: str = "", card_fields: Iterable | None = None,
                  attempt: int = 0, stage: str = "", stalled_minutes: float = 0,
                  reason: str = "", question_text: str = "", retry_url: str = "") -> dict:
    try:
        _minutes = round(float(stalled_minutes or 0), 1)
    except (TypeError, ValueError):
        _minutes = 0.0
    return {"kind": kind, "text": text, "repo_key": repo_key or "",
            "issue_number": native_issue_number(issue_number or 0), "conv_id": conv_id or "",
            "user_id": norm_uid(uid), "note": note,
            "issue_title": str(issue_title or "").strip(),
            "pr_titles": [str(x).strip() for x in (pr_titles or []) if str(x or "").strip()],
            "event_url": str(event_url or "").strip(),
            "card_fields": _norm_card_fields(card_fields),
            "attempt": int(attempt or 0),
            "stage": str(stage or "").strip(),
            "stalled_minutes": _minutes,
            "reason": str(reason or "").strip(),
            "question_text": str(question_text or "").strip(),
            "retry_url": str(retry_url or "").strip()}


def _event_bucket() -> str:
    return str(int(time.time() // 90))



async def _backfill_existing_row(track: str, ctype: str,
                                 sent: list, failed: list, skipped: dict) -> bool:
    from src.domains.runtime.im import outbox as OB
    try:
        row = await asyncio.to_thread(OB.get_row, track)
    except Exception:
        row = None
    if row is None:
        return False
    status = str(row.get("status") or "")
    if status == "sent":
        # 终态行的回填只用于「同一事件已在途/已发」的并发去重：不冒充本轮 sent
        # （架构守护 Critical-2：此前报 sent 会让监控显示正常、实际没发）
        skipped[ctype] = "deduped_existing"
        _bump("deduped")
    elif status in ("pending", "sending"):
        skipped[ctype] = "queued"
    else:
        failed.append(ctype)
        skipped[ctype] = str(row.get("last_error") or status)
    return True


async def _handle_target(target: dict, *, uid: int | str, kind: str, text: str,
                         repo_key: str, issue_number: int, conv_id: str,
                         note: str, eng, dedupe: bool, OB,
                         issue_title: str = "",
                         pr_titles: Iterable[str] | None = None,
                         event_url: str = "", event_key: str = "",
                         card_fields: Iterable | None = None,
                         attempt: int = 0, stage: str = "", stalled_minutes: float = 0,
                         reason: str = "", question_text: str = "",
                         retry_url: str = "") -> None:
    sent: list = target.setdefault("_sent", [])
    failed: list = target.setdefault("_failed", [])
    skipped: dict = target.setdefault("_skipped", {})
    inst = str(target.get("installation_id") or "")
    ctype = str(target.get("channel_type") or "")
    cid = str(target.get("chat_id") or "") or await asyncio.to_thread(p2p_chat_id, inst)

    _deg = str(target.get("_degraded_note") or "")
    if _deg:
        note = f"{note}\n{_deg}" if note else _deg
    payload = _make_payload(kind, text, repo_key, issue_number, conv_id, uid, note,
                            issue_title=issue_title, pr_titles=pr_titles,
                            event_url=event_url, card_fields=card_fields, attempt=attempt,
                            stage=stage, stalled_minutes=stalled_minutes, reason=reason,
                            question_text=question_text, retry_url=retry_url)
    track = OB.out_track_id(uid, kind, repo_key, issue_number, ctype, inst,
                            event_key=event_key) if OB else ""
    inserted = False
    if OB is not None and track:
        if not cid:
            # no_binding 一步落终态（QA #1314 m2：消除「pending → failed」两步写崩溃窗口；
            # 已存在（replace=False）时 mark_failed_no_attempt 兜底覆盖 pending/sending 行）
            _bump("skipped_no_binding")
            skipped[ctype] = "no_binding"
            try:
                inserted = await asyncio.to_thread(
                    OB.enqueue, out_track_id=track, installation_id=inst,
                    channel_type=ctype, channel_chat_id=cid, payload=payload,
                    expires_at=OB.new_expiry(), status="failed",
                    last_error="no_binding", replace=not dedupe)
                if not inserted:
                    await asyncio.to_thread(OB.mark_failed_no_attempt, track, "no_binding")
            except Exception as e:
                log.warning("[im-notify] outbox no_binding enqueue failed inst=%s: %s", inst, e)
            return
        try:
            inserted = await asyncio.to_thread(
                OB.enqueue, out_track_id=track, installation_id=inst,
                channel_type=ctype, channel_chat_id=cid, payload=payload,
                expires_at=OB.new_expiry(), replace=not dedupe)
        except Exception as e:
            log.warning("[im-notify] outbox enqueue failed inst=%s: %s", inst, e)

        if not inserted:
            # Critical-2：单号已存在且旧行**已落终态** → 这是新一轮触达（事件实例不同），
            # 必须发出去；用 90s 事件桶派生新单号（同事件并发仍同桶 → 仍只 1 行）。
            old = await asyncio.to_thread(OB.get_row, track)
            if old and str(old.get("status") or "") in ("sent", "failed", "expired"):
                # Issue #5453：带显式 episode（event_key）时沿用同一键——同一停滞期
                # 的重复派发应命中同一终态行并回填，不因 90s 桶被误判成新一轮而重发。
                track = OB.out_track_id(uid, kind, repo_key, issue_number, ctype, inst,
                                        event_key=event_key or _event_bucket())
                try:
                    inserted = await asyncio.to_thread(
                        OB.enqueue, out_track_id=track, installation_id=inst,
                        channel_type=ctype, channel_chat_id=cid, payload=payload,
                        expires_at=OB.new_expiry(), replace=not dedupe)
                except Exception as e:
                    log.warning("[im-notify] outbox re-enqueue failed inst=%s: %s", inst, e)

    if not cid:
        _bump("skipped_no_binding")
        skipped[ctype] = "no_binding"
        return

    if OB is not None and track and not inserted:
        if await _backfill_existing_row(track, ctype, sent, failed, skipped):
            return

    if eng is None:
        _bump("sent_failed")
        _bump("queued")
        failed.append(ctype)
        skipped[ctype] = "engine_down"
        # 行保持 pending（不置失败）：等租约持有者消费 —— 引擎不在本进程不是行的错
        return

    # Issue #3799：暂停渠道不投递（先于认领判，行保持 pending，内容不丢）
    health = getattr(eng, "health_tracker", None) if eng is not None else None
    if health is not None:
        try:
            if await asyncio.to_thread(health.is_paused, inst):
                _bump("channel_paused")
                skipped[ctype] = "channel_paused"
                # 在 **target** 上打标记（PR #1983 R2 复审 Optional）：`skipped` 是
                # ctype 级汇总，同类型多安装时健康那条会被误判成暂停（并在收尾记一次
                # 降级、覆盖 skipped 文案）。
                target["_paused_reason"] = "channel_paused"
                log.info("[im-notify] channel paused, delivery deferred inst=%s type=%s",
                         inst, ctype)
                return
        except Exception as e:
            log.debug("[im-notify] health check skipped inst=%s: %s", inst, e)

    # 内联投递前原子认领（QA #1314 M1）：pending → sending，与 1s 消费者互斥
    if OB is not None and track:
        try:
            claimed = await asyncio.to_thread(OB.claim_for_sending, track)
        except Exception:
            claimed = True
        if not claimed:
            if await _backfill_existing_row(track, ctype, sent, failed, skipped):
                return

    _bump("channels")
    card, text_card = build_cards_from_payload(payload)
    ok, degraded, reason = await _deliver(eng, target, cid, card, text_card)
    if not ok and reason == "offline":
        # 渠道没连上：算"跳过"而不是"失败"（失败留给真连上但发不出去的）。
        # 行保持 pending：本进程 Supervisor 没连上 ≠ 别的主控没连上（租约路由语义）。
        _bump("skipped_offline")
        _bump("queued")
        skipped[ctype] = "offline"
        # 认领了的 sending 行回 pending（留给租约持有实例接力）
        if OB is not None and track:
            try:
                await asyncio.to_thread(OB.release_sending, track)
            except Exception as _e:
                log.debug(f"src/domains/runtime/im/notify.py best-effort skipped: {_e}")
        return
    if degraded:
        _bump("degraded_text")
        if ok:
            _register_numbered_reply(cid, conv_id, repo_key, issue_number)
    if ok:
        _bump("sent_ok")
        sent.append(ctype)
    else:
        _bump("sent_failed")
        failed.append(ctype)
        skipped[ctype] = reason or "send_failed"

    if OB is not None and track:
        try:
            if ok:
                await asyncio.to_thread(OB.mark_sent, track)
            else:
                await asyncio.to_thread(OB.mark_failed, track, reason or "send_failed")
        except Exception as e:
            log.warning("[im-notify] outbox mark failed inst=%s: %s", inst, e)


def _store_paused_types(targets: list[dict]) -> tuple[list[str], set[str]]:
    out: list[str] = []
    paused_insts: set[str] = set()
    try:
        from src.domains.runtime.im.channel_health import (
            ChannelHealthTracker, default_store)
        # 与异步路径 health.is_paused 同口径：暂停态过期（stale）不等于可用，
        # 只有成功恢复才清除 paused，避免同步入队把 stale 渠道当可用。
        tracker = ChannelHealthTracker(store=default_store())
        for target in targets:
            inst = str(target.get("installation_id") or "")
            if not inst or not tracker.is_paused(inst):
                continue
            paused_insts.add(inst)
            ct = str(target.get("channel_type") or "")
            if ct and ct not in out:
                out.append(ct)
    except Exception as e:
        log.debug("[im-notify] paused store check skipped: %s", e)
    return out, paused_insts


def _record_sync_degradations(targets: list[dict], paused_insts: set[str]) -> None:
    if not paused_insts:
        return
    try:
        from src.domains.runtime.im.channel_health import (
            ChannelHealthTracker, default_store)
        tracker = ChannelHealthTracker(store=default_store())
    except Exception as e:  # noqa: BLE001 - 健康态不可用不阻断通知
        log.debug("[im-notify] sync degradation tracker skipped: %s", e)
        return
    live = {str(t.get("installation_id") or ""): str(t.get("channel_type") or "")
            for t in targets
            if str(t.get("installation_id") or "") not in paused_insts}
    for target in targets:
        inst = str(target.get("installation_id") or "")
        ctype = str(target.get("channel_type") or "")
        if not inst or not ctype or inst not in paused_insts:
            continue
        alt = next((c for i2, c in live.items() if i2 != inst and c), "")
        try:
            tracker.record_degraded_delivery(inst, ctype, to=alt, ok=bool(alt))
        except Exception as e:  # noqa: BLE001 - 记录失败不得影响通知
            log.warning("[im-notify] sync record degradation failed inst=%s: %s", inst, e)


def _degradation_note(paused_types: list[str], channel_type: str, has_live: bool) -> str:
    _from = "、".join(paused_types)
    if not _from:
        return ""
    if has_live:
        return (f"⚠️ 原渠道 {_from} 不可用（paused），本条已改由"
                f"{channel_type or '其它渠道'} 送达。")
    return f"⚠️ 所有已连接渠道均暂停（{_from}），本条已排队，恢复后补投。"


def _order_targets_by_mru(user_id: int | str, targets: list[dict]) -> list[dict]:
    if len(targets) < 2:
        return targets
    try:
        from src.domains.runtime.im.channel_health import recent_successful_channels
        mru = recent_successful_channels(user_id)
    except Exception as e:
        log.debug("[im-notify] mru order skipped: %s", e)
        return targets
    if not mru:
        return targets
    rank = {str(ct): i for i, ct in enumerate(mru)}
    return sorted(targets, key=lambda t: rank.get(str(t.get("channel_type") or ""), len(rank)))


async def notify_user(user_id: int | str, kind: str, text: str, *,
                      repo_key: str = "", issue_number: int = 0, conv_id: str = "",
                      targets: Optional[Iterable[dict]] = None,
                      engine: Any = None, dedupe: bool = True,
                      issue_title: str = "",
                      pr_titles: Iterable[str] | None = None,
                      event_url: str = "", event_key: str = "",
                      card_fields: Iterable | None = None,
                      attempt: int = 0, stage: str = "", stalled_minutes: float = 0,
                      reason: str = "", question_text: str = "",
                      retry_url: str = "") -> dict:
    uid = norm_uid(user_id or 0)
    if not uid:
        return {"skipped": "no_user", "sent": [], "failed": []}
    if await asyncio.to_thread(pref_denied, uid, repo_key, kind):
        return {"skipped": "pref_off", "sent": [], "failed": []}
    key = f"{uid}:{kind}:{repo_key}:{issue_number}:{event_key}"
    if dedupe:
        now = time.time()
        if _DEDUPE.get(key, 0) > now:
            _bump("deduped")
            return {"skipped": "dedupe", "sent": [], "failed": []}
        _DEDUPE[key] = now + _DEDUPE_TTL

    eng = engine if engine is not None else _engine()
    note = f"发送时间：{time.strftime('%Y-%m-%d %H:%M')}"

    pick = list(targets) if targets is not None else await asyncio.to_thread(active_targets, uid)

    # Issue #5453：停滞通知渠道 MRU 优先（只读 outbox 最近 sent；失败返回空 → 保持原顺序）。
    if kind in _STALL_KINDS:
        pick = _order_targets_by_mru(uid, pick)

    try:
        from src.domains.runtime.im import outbox as OB
    except Exception:
    # Issue #5453：paused 渠道降级事实写进送达卡片的 note（发送前预判，避免"静默改投"）。
        OB = None

    health = getattr(eng, "health_tracker", None) if eng is not None else None
    _paused_types: list[str] = []
    _paused_insts: set[str] = set()
    if kind in _STALL_KINDS and health is not None:
        for target in pick:
            try:
                _paused = await asyncio.to_thread(
                    health.is_paused, str(target.get("installation_id") or ""))
            except Exception:
                _paused = False
            if _paused:
                _paused_insts.add(str(target.get("installation_id") or ""))
                _ct = str(target.get("channel_type") or "")
                if _ct and _ct not in _paused_types:
                    _paused_types.append(_ct)
        if _paused_types:
            _from = "、".join(_paused_types)
            # 「可用渠道」按 installation 判定：同类型另一条健康安装也算可用（PR #1983 口径）。
            _live = [t for t in pick
                     if str(t.get("installation_id") or "") not in _paused_insts]
            if _live:
                for target in _live:
                    target["_degraded_note"] = (
                        f"⚠️ 原渠道 {_from} 不可用（paused），本条已改由"
                        f"{target.get('channel_type') or '其它渠道'} 送达。")
            else:
                for target in pick:
                    target["_degraded_note"] = (
                        f"⚠️ 所有已连接渠道均暂停（{_from}），本条已排队，恢复后补投。")

    _bump("attempted")
    # 多渠并发（2026-11-18）：顺序 await 会让微信先到、飞书晚 1~2s（用户体感"不是同时"）。
    # 每个 target 内部自成闭环（独立 outbox 行/独立成败），并发互不影响。
    await asyncio.gather(*[
        _handle_target(target, uid=uid, kind=kind, text=text,
                       repo_key=repo_key, issue_number=issue_number,
                       conv_id=conv_id, note=note, eng=eng,
                       dedupe=dedupe, OB=OB,
                       issue_title=issue_title, pr_titles=pr_titles,
                       event_url=event_url, event_key=event_key,
                       card_fields=card_fields, attempt=attempt,
                       stage=stage, stalled_minutes=stalled_minutes, reason=reason,
                       question_text=question_text, retry_url=retry_url)
        for target in pick
    ])

    # 已成功的 target（installation → channel_type）。降级判定按 **installation** 区分
    # 「其它渠道」（PR #1983 审查 Optional）：同一收件人另一条**同类型**健康微信实例
    # 送达也是成功降级，不能按 channel_type 去重记成 no_fallback。
    ok_by_inst = {str(t.get("installation_id") or ""): str(t.get("channel_type") or "")
                  for t in pick if t.get("_sent")}
    sent = [c for t in pick for c in t.pop("_sent", [])]
    failed = [c for t in pick for c in t.pop("_failed", [])]
    skipped: dict = {}
    for t in pick:
        skipped.update(t.pop("_skipped", {}))

    # Issue #6662：成功投递刷新 last_ok_at（可用性真源；节流由 tracker 内部负责）。
    if health is not None:
        for _inst, _ctype in ok_by_inst.items():
            if not _inst:
                continue
            try:
                await asyncio.to_thread(health.record_ok, _inst, _ctype)
            except Exception as e:
                log.debug("[im-notify] record ok skipped inst=%s: %s", _inst, e)

    # Issue #3799：暂停渠道的降级记录——本次扇出里已成功的其它安装即「改用 X 且成功」；
    # 一个都没有 → no_fallback（内容留在 outbox pending，恢复后补投）。
    health = getattr(eng, "health_tracker", None) if eng is not None else None
    if health is not None:
        for target in pick:
            # 按 target 标记判定（PR #1983 R2 复审 Optional）：同类型两条安装时
            # ctype 级 `skipped` 分不清哪条被暂停，健康那条会被误记一次降级。
            paused = str(target.pop("_paused_reason", "") or "")
            ctype = str(target.get("channel_type") or "")
            inst = str(target.get("installation_id") or "")
            if not ctype or not inst or paused != "channel_paused":
                continue
            alt = next((c for i2, c in ok_by_inst.items() if i2 != inst and c), "")
            if alt:
                skipped[ctype] = f"channel_paused_degraded_to:{alt}"
            try:
                # 事件循环内不做同步 sqlite 写（insert+commit）：与 outbox 侧口径一致
                await asyncio.to_thread(health.record_degraded_delivery,
                                        inst, ctype, to=alt, ok=bool(alt))
            except Exception as e:
                log.warning("[im-notify] record degradation failed inst=%s: %s", inst, e)

    log.info("[im-notify] kind=%s user=%s issue=%s#%s sent=%s failed=%s skipped=%s",
             kind, uid, repo_key, issue_number, sent, failed, skipped)
    return {"sent": sent, "failed": failed, "skipped": skipped}


def enqueue_user_notify(user_id, kind: str, text: str, *, dedupe: bool = True,
                        repo_key: str = "", issue_number: int = 0, conv_id: str = "",
                        issue_title: str = "", pr_titles=None, event_url: str = "",
                        event_key: str = "", card_fields: Iterable | None = None,
                        attempt: int = 0, stage: str = "",
                        stalled_minutes: float = 0, reason: str = "",
                        question_text: str = "", retry_url: str = "") -> bool:
    from src.domains.runtime.im import outbox as OB

    uid = norm_uid(user_id or 0)
    if not uid:
        return False
    if pref_denied(uid, repo_key, kind):
        return False
    try:
        targets = active_targets(uid)
    except Exception as e:  # noqa: BLE001
        log.warning("[im-notify] enqueue_user_notify targets failed user=%s: %s", uid, e)
        return False
    if not targets:
        return False

    queued = False
    # Issue #5453：MRU/降级注明只用于停滞类；其余 kind 保持既有顺序与文案。
    _paused_types: list[str] = []
    _paused_insts: set[str] = set()
    if kind in _STALL_KINDS:
        targets = _order_targets_by_mru(uid, targets)
        _paused_types, _paused_insts = _store_paused_types(targets)
        _record_sync_degradations(targets, _paused_insts)
    _live = [t for t in targets
             if str(t.get("installation_id") or "") not in _paused_insts]
    _base_note = f"发送时间：{time.strftime('%Y-%m-%d %H:%M')}"
    for target in targets:
        inst = str(target.get("installation_id") or "")
        ctype = str(target.get("channel_type") or "")
        if not inst or not ctype:
            continue
        try:
            cid = p2p_chat_id(inst) or ""
            _note = _base_note
            if _paused_types:
                _deg = _degradation_note(_paused_types, ctype, bool(_live) and
                                         inst not in _paused_insts)
                if _deg:
                    _note = f"{_note}\n{_deg}"
            payload = _make_payload(kind, text, repo_key, issue_number, conv_id, uid, _note,
                                    issue_title=issue_title, pr_titles=pr_titles,
                                    event_url=event_url, card_fields=card_fields,
                                    attempt=attempt, stage=stage,
                                    stalled_minutes=stalled_minutes, reason=reason,
                                    question_text=question_text, retry_url=retry_url)
            # 同一 issue 的同类告警会重复（同一单号 → 旧行已 sent，新告警被幂等吞掉）：
            # 交接异常按 90s 事件桶派生单号；Issue #5453 停滞按显式 episode 键派生。
            _ev_key = event_key or (_event_bucket() if kind == "handoff_alert" else "")
            track = OB.out_track_id(uid, kind, repo_key, issue_number, ctype, inst,
                                    event_key=_ev_key)
            if not cid:
                OB.enqueue(out_track_id=track, installation_id=inst,
                           channel_type=ctype, channel_chat_id="", payload=payload,
                           expires_at=OB.new_expiry(), status="failed",
                           last_error="no_binding", replace=not dedupe)
                queued = True
                continue
            if OB.enqueue(out_track_id=track, installation_id=inst,
                          channel_type=ctype, channel_chat_id=cid, payload=payload,
                          expires_at=OB.new_expiry(), replace=not dedupe):
                queued = True
            else:
                # 已有同 track 行（去重）：命中即视为已入队，不再重复投递
                queued = True
        except Exception as e:  # noqa: BLE001
            log.warning("[im-notify] enqueue failed inst=%s: %s", inst, e)
    return queued


def schedule_notify(user_id: int | str, kind: str, text: str, **kw) -> bool:
    uid = norm_uid(user_id or 0)
    if not uid:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 同步线程（如 FastAPI 的 def 端点跑在线程池里）：把上下文一并带进入队，
        # 否则卡片会丢仓库/Issue/事件链接（Issue: 交接异常告警按钮）。
        try:
            _inum = int(kw.get("issue_number") or 0)
        except (TypeError, ValueError):
            _inum = 0
        return enqueue_user_notify(
            uid, kind, text,
            dedupe=bool(kw.get("dedupe", True)),
            repo_key=str(kw.get("repo_key") or ""),
            issue_number=_inum,
            conv_id=str(kw.get("conv_id") or ""),
            issue_title=str(kw.get("issue_title") or ""),
            pr_titles=kw.get("pr_titles") or None,
            event_url=str(kw.get("event_url") or ""),
            card_fields=kw.get("card_fields") or None,
            attempt=int(kw.get("attempt") or 0),
            event_key=str(kw.get("event_key") or ""),
            stage=str(kw.get("stage") or ""),
            stalled_minutes=kw.get("stalled_minutes") or 0,
            reason=str(kw.get("reason") or ""),
            question_text=str(kw.get("question_text") or ""),
            retry_url=str(kw.get("retry_url") or ""))
    task = loop.create_task(notify_user(uid, kind, text, **kw))

    def _done(t: asyncio.Task) -> None:
        try:
            t.result()
        except Exception as e:
            log.warning("[im-notify] task failed kind=%s user=%s: %s", kind, uid, e)

    task.add_done_callback(_done)
    return True


_CHANNEL_LABELS = {"wechat": "微信", "wecom": "企业微信", "feishu": "飞书",
                   "dingtalk": "钉钉", "qq": "QQ"}


def notify_channel_unavailable(state: dict, reason: str) -> bool:
    """渠道持续不可用（firing）时通知归属人重新绑定，避免只落 ERROR 日志。

    走 `schedule_notify`：事件循环内异步扇出、无循环时同步入队，渠道降级由既有
    notify_user 口径处理——失效渠道被跳过，内容经其它健康渠道送达或排队补投。
    """
    owner = norm_uid((state or {}).get("owner_id") or 0)
    if not owner:
        return False
    inst = str((state or {}).get("installation_id") or "")
    ctype = str((state or {}).get("channel_type") or "wechat")
    label = _CHANNEL_LABELS.get(ctype, ctype)
    text = (f"{label}渠道已持续不可用（安装 {inst}），会话可能已失效：{reason or '连续暂停'}。\n"
            f"请在管理台重新扫码或执行 relogin 恢复；恢复前该渠道的通知会改由其它可用渠道"
            f"送达或排队补投。")
    retry_url = ""
    try:
        from src.domains.runtime.handoff_guard import _public_base

        base = _public_base()
        if base:
            retry_url = f"{base}/#im-channel"
    except Exception:  # noqa: BLE001 - 链接缺失不影响通知本身
        retry_url = ""
    fields = [("🔌 渠道", label)]
    if inst:
        fields.append(("🆔 安装", inst))
    return schedule_notify(
        owner, "channel_unavailable", text,
        event_key=f"channel_unavailable:{inst}",
        reason=str(reason or ""), card_fields=fields, retry_url=retry_url)


# Issue #6139：三族通知（task / awaiting / pending_review）的会话模板唯一实现。
# 此前 issues_center 三份协程各拼一份 add_message 文案，降级口径与措辞容易漂移；
# 现在模板只在这里维护，入口只负责把业务正文传进来。
_CONV_NOTE_HEADERS = {
    "task": "📋 任务已分配 · Issue #{n}",
    "awaiting": "❓ 需要你补充信息 · Issue #{n}",
    "pending_review": "🔎 需要你审核确认 · Issue #{n}",
}


def _write_conv_note(conv_id: str, kind: str, *, issue_number: "int | str" = 0,
                     repo_key: str = "", issue_title: str = "", body: str = "") -> bool:
    if not conv_id:
        return False
    header = _CONV_NOTE_HEADERS.get(kind)
    if not header:
        return False
    try:
        from src.kernel.repo_key import from_repo_key
        _repo_full = from_repo_key(repo_key) or repo_key
    except Exception:  # noqa: BLE001 - 只影响展示
        _repo_full = repo_key
    lines = [header.format(n=issue_number), "", f"仓库: {_repo_full}"]
    if kind != "task" and (issue_title or "").strip():
        lines.append(f"标题: {issue_title}")
    lines += ["", body]
    try:
        from src.kernel.session_manager import add_message
        add_message(conv_id, "agent", "\n".join(lines))
        return True
    except Exception as e:  # noqa: BLE001 - 会话写失败不阻断通知扇出
        log.warning("[im-notify] write conv note failed conv=%s kind=%s: %s", conv_id, kind, e)
        return False


def notify_issue_event(repo_key: str, issue_number: "int | str", kind: str, text: str,
                       conv_id: str = "", event_url: str = "",
                       fields: Iterable | None = None, attempt: int = 0,
                       issue_title: str = "", event_key: str = "", stage: str = "",
                       stalled_minutes: float = 0, reason: str = "",
                       question_text: str = "", retry_url: str = "",
                       pr_titles: Iterable[str] | None = None,
                       dedupe: bool = True) -> bool:
    uid, conv, _title = _issue_owner(repo_key, issue_number)
    if not uid:
        log.info("[im-notify] no owner for %s#%s, skip kind=%s", repo_key, issue_number, kind)
        return False
    # #6139（2026-12-08）：dedupe 透传——调用方自带纪元级防抖（如失败告警的
    # FAILURE_ALERTED{epoch} marker）时传 False，避免 outbox 同单号幂等把新纪元
    # 通知吞掉（INSERT OR IGNORE 对历史 sent/failed 行静默）。
    return schedule_notify(uid, kind, text, repo_key=repo_key, issue_number=issue_number,
                    conv_id=conv_id or conv, event_url=event_url,
                    card_fields=_norm_card_fields(fields), attempt=int(attempt or 0),
                    issue_title=str(issue_title or _title or ""),
                    event_key=event_key, stage=stage,
                    stalled_minutes=stalled_minutes, reason=reason,
                    question_text=question_text, retry_url=retry_url,
                    pr_titles=pr_titles, dedupe=dedupe)


async def notify_issue_event_async(repo_key: str, issue_number: "int | str", kind: str, text: str,
                                   *, user_id=None, conv_id: str = "", issue_title: str = "",
                                   pr_titles: Iterable[str] | None = None,
                                   conv_note_text: str = "", event_url: str = "",
                                   fields: Iterable | None = None, attempt: int = 0) -> dict:
    if user_id is None:
        uid, conv, title = _issue_owner(repo_key, issue_number)
    else:
        uid, conv, title = norm_uid(user_id or 0), "", ""
    _conv = conv_id or conv
    if conv_note_text:
        _write_conv_note(_conv, kind, issue_number=issue_number, repo_key=repo_key,
                         issue_title=issue_title or title, body=conv_note_text)
    if not uid:
        log.info("[im-notify] no user for %s#%s, skip kind=%s", repo_key, issue_number, kind)
        return {"sent": [], "failed": [], "skipped": {}}
    return await notify_user(uid, kind, text, repo_key=repo_key, issue_number=issue_number,
                             conv_id=_conv, issue_title=str(issue_title or title or "").strip(),
                             pr_titles=pr_titles, event_url=event_url,
                             card_fields=_norm_card_fields(fields), attempt=int(attempt or 0))


def notify_repo_group(repo_key: str, kind: str, text: str, *, issue_number: int = 0,
                      discriminator: str = "", issue_title: str = "", stage: str = "",
                      stalled_minutes: float = 0, reason: str = "",
                      question_text: str = "", retry_url: str = "",
                      event_url: str = "") -> dict:
    res = {"queued": 0, "reason": ""}
    if not repo_key:
        res["reason"] = "no_repo"
        return res
    try:
        rows = []
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    "SELECT im_chat_id, im_provider, im_app_id, notify_enabled FROM repo_im_group_binding "
                    "WHERE repo_key=? AND im_chat_id<>'' "
                    "AND LOWER(COALESCE(NULLIF(im_provider,''),'feishu'))='feishu' "
                    "AND COALESCE(notify_enabled,0)=1", (repo_key,))
                rows = c.fetchall() or []
            except Exception as e:
                log.warning("[im-notify] read group binding failed repo=%s: %s", repo_key, e)
                rows = []
        if not rows:
            res["reason"] = "no_binding"
            return res

        from src.domains.runtime.im import outbox as OB
        from src.domains.runtime.im.engine_wiring import get_active_installation
        note = f"发送时间：{time.strftime('%Y-%m-%d %H:%M')}"
        payload = {"kind": kind, "text": text, "repo_key": repo_key,
                   "issue_number": native_issue_number(issue_number or 0), "conv_id": "",
                   "user_id": 0, "note": note,
                   "issue_title": str(issue_title or "").strip(),
                   "stage": str(stage or "").strip(),
                   "stalled_minutes": float(stalled_minutes or 0),
                   "reason": str(reason or "").strip(),
                   "question_text": str(question_text or "").strip(),
                   "retry_url": str(retry_url or "").strip(),
                   "event_url": str(event_url or "").strip()}
        for chat_id, provider, app_id, _notify_enabled in rows:
            provider = str(provider or "feishu").strip() or "feishu"
            inst = get_active_installation("repo", repo_key=repo_key,
                                           channel_type=provider,
                                           app_id=str(app_id or "").strip())
            if not inst:
                log.info("[im-notify] group repo=%s provider=%s app=%s no active installation",
                         repo_key, provider, "set" if app_id else "")
                continue
            iid = str(inst.get("installation_id") or "")
            track = OB.out_track_id(0, kind, repo_key, native_issue_number(issue_number or 0),
                                    provider, iid, event_key=discriminator)
            ok = OB.enqueue(out_track_id=track, installation_id=iid,
                            channel_type=provider, channel_chat_id=str(chat_id or ""),
                            payload=payload, expires_at=OB.new_expiry(),
                            chat_type="group")
            res["queued"] += 1 if ok else 0
        if not res["queued"]:
            res["reason"] = "no_active_installation"
        return res
    except Exception as e:
        log.warning("[im-notify] notify_repo_group failed repo=%s kind=%s: %s",
                    repo_key, kind, e)
        res["reason"] = "error"
        return res


__all__ = ["notify_user", "notify_issue_event", "notify_issue_event_async",
           "notify_repo_group", "schedule_notify",
           "build_card", "build_cards_from_payload", "active_targets", "p2p_chat_id",
           "stats", "issue_url", "resolve_engine", "set_running_app", "pref_denied",
           "pref_denied_many"]
