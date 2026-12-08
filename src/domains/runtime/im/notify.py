"""IM 通知扇出（2026-11-10 A4）—— 任务分配 / 待澄清 / 待审核 / 完成 主动触达所有已连接渠道。

背景：旧实现只认「用户本人的飞书 bot」（issues_center._resolve_user_chat_bot 写死
channel_type="feishu"），用户没绑飞书时这类通知被静默跳过（reason=no_installation）。

本模块做的事：
  1. 目标 = grape_t_channel_installation(scope=user, status=active) ∩ Supervisor 活渠道；
     未连上的渠道跳过并计数（不静默）。
  2. 会话 = grape_t_channel_chat_session_binding 里该安装的 p2p 行（用户需先私聊过机器人）；
     没有绑定的渠道跳过并计数。
  3. 内容 = 单份 Card IR → 各渠道 renderer 渲染；无 RICH_CARD 的渠道降级 render_text
     （标题+正文+编号选项），并登记 pending selection → 回数字即把该渠道接入该任务会话
     （复用 handler_async._handle_selection 的 "chat" 动作，不新增命令）。
  4. 发送 = 每渠独立、失败重试 RETRY 次、一渠失败不影响其他渠；计数走 stats()。
  5. 幂等 = (user, kind, repo, issue) 在 _DEDUPE_TTL 内只发一轮（agent 重试风暴兜底）。

Issue #2261（2026-11-12）：
  6. 引擎解析 = resolve_engine() 多源（engine_wiring 注册点 → grape_server → main →
     app.state），修三进程下恒 None → engine_down 的根因；
  7. 出站 = 逐渠道落 outbox（src/im/outbox.py，grape_t_channel_outbound_card 补列），
     本进程可投立即投；engine_down/offline 保持 pending 由租约持有实例接力；
     no_binding 落 failed 可见可重发。

不负责：LLM / ChatAgent 触发。通知纯静态内容（与 _run_notify 同规约 §十）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Iterable, Optional

# Issue #3055：issue 编号判定/强转内核唯一入口
from src.kernel.issue_ident import native_issue_number, is_actionable_issue_number
from src.kernel.owner_db import db_pair

# 本文件属 runtime 域，IM 引擎却在 mgmt 进程里执行：issue / repo_im_group_binding
# 都是 runtime 基表，进程本域连接会 1146（通知因此静默不发）。绑 runtime owner 代理。
db, db_lock = db_pair("runtime")

# Issue #3510：user id 归一内核唯一入口（UUID 账号原样保留）
from src.kernel.user_ids import norm_uid

log = logging.getLogger(__name__)

RETRY = 2                 # 每渠发送尝试次数（1 次首发 + 1 次重试）
_RETRY_BACKOFF = 0.4      # 秒（第 n 次重试等待 n*_RETRY_BACKOFF）
_DEDUPE_TTL = 90.0        # 同一事件去重窗口（秒）
_PENDING_TTL = 1800.0     # 回数字选择的有效期（30 分钟）

# outbox payload 的统一键集（入队与消费重建卡片共用一份口径——QA #1314 S5 data clump）
_PAYLOAD_KEYS = ("kind", "text", "repo_key", "issue_number", "conv_id", "user_id", "note",
                 "issue_title", "pr_titles", "event_url", "card_fields", "attempt",
                 "stage", "stalled_minutes", "reason", "question_text", "retry_url")

_DEDUPE: dict[str, float] = {}
_STATS: dict[str, int] = {
    "attempted": 0,        # 通知批次
    "channels": 0,         # 逐渠发送尝试
    "sent_ok": 0,
    "sent_failed": 0,
    "skipped_offline": 0,     # 渠道没连上（Supervisor 无活渠道）
    "skipped_no_binding": 0,  # 该渠道没私聊过机器人，无 p2p 会话
    "degraded_text": 0,       # 卡片降级为文本（无 RICH_CARD）
    "deduped": 0,
    "queued": 0,              # #2261：入队待租约持有实例接力（engine_down/offline 场景）
    "channel_paused": 0,      # #3799：渠道被风控暂停 → 不投递（内容留 pending，恢复后补投）
}


def stats() -> dict:
    """通知计数快照（/api/im/status 的 notify 段读取）。"""
    return dict(_STATS)


def _bump(key: str, n: int = 1) -> None:
    _STATS[key] = _STATS.get(key, 0) + n


def _reset_for_tests() -> None:
    _DEDUPE.clear()
    for k in _STATS:
        _STATS[k] = 0


# ---------------------------------------------------------------- 内容（Card IR）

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
}

# Issue #5453：渠道 MRU 优选与「降级注明」只服务停滞类通知，避免扩散到全 kind。
_STALL_KINDS = frozenset({"stalled", "runtime_stalled", "runtime_blocked"})


def task_chat_url(repo_key: str, conv_id: str) -> str:
    """会话深链：/app/<owner>/<repo>/#chat/<conv_id>。

    awaiting / pending_review / task 的会话按钮目标——直达 Chat 视图并选中该会话
    （ChatView.openConvId 原生支持 conv_id 直连）。conv_id 为 UUID，无 / 与 :，
    hash 路由往返安全。基址口径同 task_conv_url。
    """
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
    """任务详情页深链：/app/<owner>/<repo>/#tasks/<N>。

    error / handoff_alert 的主按钮目标（排障现场：结果/日志/重派入口都在任务详情页）。
    基址同 event_detail_url 口径：meta web_base_url → 公网可达才出，否则返回空。
    """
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
    """repo_key → Issue 公开页（host/路径按平台卡方言派生；坏值 → 空）。"""
    try:
        # P1-12：host/路径段按平台卡方言派生（kernel.repo_key.issue_web_url 单源），
        # 不再二分 github/gitlab/其余 gitcode —— gitee 仓此前会指向 gitcode.com。
        from src.kernel.repo_key import issue_web_url
        # Issue #3055：ident 保形（原 int() 对 IK* 抛错 → 链接恒空）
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
    """卡片字段值截断（标题类文本可能很长，字段块不换行）。"""
    s = str(v or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def build_card(kind: str, *, text: str, repo_key: str = "", issue_number: int = 0,
               conv_id: str = "", note: str = "", numbered: bool = False,
               issue_title: str = "", pr_titles: Iterable[str] | None = None,
               event_url: str = "", card_fields: Iterable | None = None,
               attempt: int = 0, stage: str = "", stalled_minutes: float = 0,
               reason: str = "", question_text: str = "", retry_url: str = "") -> Any:
    """通知内容 → Card IR（同一份内容各渠道自行渲染，业务层不出现平台格式）。"""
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
        from src.domains.runtime.handoff_guard import ESCALATE_AT as _esc  # 次数单源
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
    # 待澄清 / 待审核这类「用户要拍板」的通知：带上 Issue 标题（以及关联 PR 标题），
    # 否则卡片只有 #1234 一个编号，用户得回平台才知道要审什么。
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
    # Issue #5453：停滞卡片四要素（阶段/时长/原因/问题原文），复用一个 fields 区块渲染。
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
            # 无富文本/无按钮的渠道：链接必须落进正文，否则点了没处可去
            blocks.append(text_block(f"🔎 事件详情：{event_url}"))
    if retry_url:
        blocks.append(row_block(Action(id="retry-stage", label="🔁 重派本阶段",
                                       style=ButtonStyle.PRIMARY, url=retry_url)))
        if numbered:
            blocks.append(text_block(f"🔁 重派本阶段：{retry_url}"))

    tone = {"awaiting": Tone.WARNING, "pending_review": Tone.WARNING,
            "done": Tone.SUCCESS, "error": Tone.DANGER, "handoff_alert": Tone.DANGER,
            "pipeline_failed": Tone.DANGER, "stalled": Tone.WARNING,
            "runtime_stalled": Tone.WARNING, "runtime_blocked": Tone.WARNING}.get(
                kind, Tone.INFO)
    return Card(title=title, tone=tone, blocks=tuple(blocks), hint=note or "")


def build_cards_from_payload(payload: dict) -> tuple:
    """outbox payload → (card, text_card)（消费者重投与本进程内联投递共用，QA #1314 S5）。

    payload 键集见 _PAYLOAD_KEYS；text_card 为编号选项降级版（无 RICH_CARD 渠道用）。
    """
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
    """当前进程库的游标（调用期解析 DEVOPS_DB_PATH；自有 DSN 拓扑由 owner 域忽略）。"""
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path
    conn = _connect(default_db_path())
    try:
        yield conn.cursor()
    finally:
        try:
            conn.close()
        except Exception as _e:      # 共享连接 close() 是空操作；自建连接关失败不影响读口
            log.debug(f"src/domains/runtime/im/notify.py cursor close skipped: {_e}")


def active_targets(user_id: int | str) -> list[dict]:   # Issue #3510：接受 UUID 字符串
    """该用户可通知的安装：每渠道取最新一条 active（多渠并存全都要）。"""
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
    """该安装下与用户的 p2p 会话 id（优先非话题会话；无则空）。"""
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
        if "#" not in cid:          # Slack 话题会话 "Dxxx#ts" 不适合主动推送
            return cid
        plain = plain or cid
    return plain


# 运行中 ASGI app 引用（lifespan 里登记，进程关闭时置空；resolve_engine 兜底用）。
# 异步函数（无 app 时返回 None），由入口模块 set_running_app 注册。
_running_asgi_app = None


def set_running_app(app) -> None:
    """入口 lifespan 登记运行中 app（resolve_engine 的 app.state 兜底来源）。"""
    global _running_asgi_app
    _running_asgi_app = app


def resolve_engine():
    """多源解析当前进程可用的 IM 引擎句柄（Issue #2261 A）。

    顺序（任一非 None 即返回）：
      ① src.domains.runtime.im.engine_wiring.get_current_engine() —— 全局注册点（A 进程主来源）
      ② src.api.grape_server.im_engine                              —— A 进程模块属性（老代码路径兜底）
      ③ 运行中 ASGI app.state.im_engine                             —— 兜底（模块属性被置空但 app 还活着）

    4 进程口径：只有 A（mgmt）进程起引擎，B/C/D 一律返回 None——它们不投递，
    只把通知写进 outbox（`engine_down` 落 pending），由 A 的消费者按租约归属补投。
    不要再 import src.api.main：单进程入口在四进程部署下不跑，且导入整包 app 有副作用。
    """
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
    """兼容别名（既有调用与测试）：resolve_engine 的唯一入口。"""
    return resolve_engine()


def _issue_owner(repo_key: str, issue_number: "int | str") -> tuple[int | str, str, str]:
    """(user_id, conv_id, title) —— 通知目标缺失时为空值。

    ``issue.user_id`` 是 TEXT（D105 后可为 UUIDv7），这里统一走 ``norm_uid``：
    数字转 int、UUID 原样保留字符串（Issue #3510），避免 UUID 归属 Issue 的通知被
    裸 ``int()`` 抛 ValueError 后静默吞成 uid=0。
    """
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


# ---------------------------------------------------------------- 发送

def _register_numbered_reply(chat_id: str, conv_id: str, repo_key: str, issue_number: int) -> None:
    """文本降级渠道：登记 pending，用户回数字 = 把该渠道接入这条任务会话。

    复用 handler_async._handle_selection 的 "chat" 动作（join_feishu_chat 是通用指针，
    与渠道无关），不新增命令语义。
    """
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
        payload["expires"] = time.time() + _PENDING_TTL   # 通知有效期放宽到 30 分钟
    except Exception as e:
        log.info("[im-notify] pending selection register skipped: %s", e)


def _render(channel, channel_type: str, card, text_card=None) -> tuple[Any, bool]:
    """(OutboundMessage, degraded)——有 RICH_CARD 走 renderer，否则文本降级。"""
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
    """(ok, degraded, reason)。单个渠道内重试 RETRY 次。

    Issue #3799：发送前查渠道健康——暂停（ret=-14 风控）的渠道直接返回
    `channel_paused`，不再把 outbox 行打成 failed（内容随行保留，恢复后补投）。
    """
    health = getattr(engine, "health_tracker", None) if engine is not None else None
    if health is not None:
        try:
            # 首次调用是全表 SELECT（同步 sqlite）→ 移出事件循环（PR #1983 审查 Optional）
            if await asyncio.to_thread(health.is_paused,
                                       str(target.get("installation_id") or "")):
                return False, False, "channel_paused"
        except Exception as e:      # 健康态读失败 → fail-open，走原路径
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
    """卡片附加字段归一（[(key, value)]，剔除空键/空值/超长值由卡片层 clip）。"""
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
    """入队 payload（键集 = _PAYLOAD_KEYS，消费侧 build_cards_from_payload 同口径）。

    ``user_id`` 统一走 ``norm_uid``：数字仍是 int（兼容既有消费侧），UUID 保留字符串
    （Issue #3510）。不要再在消费侧对它做裸 ``int()``。

    ``issue_title`` / ``pr_titles``：待澄清、待审核卡片要能说清「审的是哪份需求/哪个 PR」，
    没有就留空（消费侧渲染时跳过对应字段）。
    ``stage`` / ``stalled_minutes`` / ``reason`` / ``question_text`` / ``retry_url``：
    Issue #5453 停滞卡片的阶段/时长/原因/问题原文/重派入口。
    """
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
    """事件桶（90s，与内存去重窗口同量级）：区分「同一 (user,kind,repo,issue) 的新一轮触达」。

    不引入秒级精度是为了让并发多进程在同一事件上仍落到同一桶 → 仍是 1 行 1 次发送。
    """
    return str(int(time.time() // 90))



async def _backfill_existing_row(track: str, ctype: str,
                                 sent: list, failed: list, skipped: dict) -> bool:
    """同单号已存在：读行状态回填本轮结果（不真实重发）。返回是否已回填。"""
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
    """单渠道：入队 → 认领 → 投递 → 落终态（notify_user 的循环体，QA #1314 S2 抽取）。"""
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
    # 归属库解析统一由 outbox._conn() 负责（表归 mgmt：三库拓扑走归属库）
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
        # OB 不可用（导入失败）的退路：维持旧语义只计数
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
            # 同步 sqlite 读移出事件循环（PR #1983 审查 Optional）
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
        except Exception as e:      # 健康态读失败 → fail-open，走原路径
            log.debug("[im-notify] health check skipped inst=%s: %s", inst, e)

    # 内联投递前原子认领（QA #1314 M1）：pending → sending，与 1s 消费者互斥
    if OB is not None and track:
        try:
            claimed = await asyncio.to_thread(OB.claim_for_sending, track)
        except Exception:
            claimed = True                    # 认领不可用 → 退化为旧行为（直投）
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
    """同步路径（无事件循环）用默认健康仓储判 paused 渠道（TTL 口径同 tracker）。

    返回 (渠道类型列表, 暂停安装集合)；安装集合用于「同类型另一条健康安装仍可送达」判定。
    """
    out: list[str] = []
    paused_insts: set[str] = set()
    try:
        from src.domains.runtime.im.channel_health import (
            PAUSE_STATE_TTL_SECONDS, default_store)
        states = default_store().load()
        now = time.time()
        for target in targets:
            inst = str(target.get("installation_id") or "")
            st = states.get(inst)
            if not st or not st.paused:
                continue
            if st.last_pause_at and now - st.last_pause_at > PAUSE_STATE_TTL_SECONDS:
                continue
            paused_insts.add(inst)
            ct = str(target.get("channel_type") or "")
            if ct and ct not in out:
                out.append(ct)
    except Exception as e:      # 健康态不可读 → 不做降级声明（保持原样）
        log.debug("[im-notify] paused store check skipped: %s", e)
    return out, paused_insts


def _record_sync_degradations(targets: list[dict], paused_insts: set[str]) -> None:
    """同步入队路径补记「暂停渠道降级」事实（Issue #5453 AC3）。

    生产停滞通知经 ``asyncio.to_thread`` 调用本模块 → 无事件循环 → 走
    ``enqueue_user_notify``；该路径原先只写卡片 note、不落渠道健康记录，导致
    ``record_degraded_delivery`` 在同步路径缺失。这里用默认仓储补同一口径的
    记录（失败不影响入队）。
    """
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
    """降级事实文案：有可用渠道→改由本渠道送达；全 paused→排队恢复后补投。"""
    _from = "、".join(paused_types)
    if not _from:
        return ""
    if has_live:
        return (f"⚠️ 原渠道 {_from} 不可用（paused），本条已改由"
                f"{channel_type or '其它渠道'} 送达。")
    return f"⚠️ 所有已连接渠道均暂停（{_from}），本条已排队，恢复后补投。"


def _order_targets_by_mru(user_id: int | str, targets: list[dict]) -> list[dict]:
    """按「最近成功送达渠道」MRU 排序，未知渠道保持原顺序（稳定排序，Issue #5453）。"""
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
    """主动通知该用户的全部已连接渠道（每渠独立成败）。

    targets：测试/特殊场景显式指定（[{installation_id, channel_type, chat_id?}]）；
    缺省自动解析「active 安装 ∩ 活渠道 ∩ 有 p2p 绑定」。

    Issue #2261 B1：改「入队 + 本进程可投则立即投递」——
      1. 逐渠道写 outbox（out_track_id 主键跨进程幂等：A/B/C 并发只 1 行）；
      2. 无 p2p 绑定 → 一步落 failed/no_binding（不再静默跳过）；
      3. 本进程引擎可用 → 原子认领（pending→sending）后立即投递（成功置 sent）；
         认领失败（消费者已持有）→ 不投，回填行状态；引擎不可用 → 行保持 pending，
         由持有该安装租约的 A 实例消费者接力（≤1s 轮询）；
      4. 同单号已存在（sent/sending/pending/failed...）→ 本轮不再投递（防重复发送）。

    Issue #5453：``event_key``（停滞 episode/幂等键）进 outbox 单号与内存去重键，
    保证「同一停滞期只提醒一次、恢复后再停（新 episode）重新提醒」；扇出前按
    最近成功送达渠道 MRU 排序（偏好用户可用主渠道），paused 渠道降级事实写卡片 note。
    """
    uid = norm_uid(user_id or 0)      # UUID 原样保留；数字仍为 int（Issue #3510）
    if not uid:
        return {"skipped": "no_user", "sent": [], "failed": []}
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
        OB = None                                   # outbox 不可用 → 退化旧行为（直投）

    # Issue #5453：paused 渠道降级事实写进送达卡片的 note（发送前预判，避免"静默改投"）。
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
            except Exception as e:      # 降级记录失败不得影响通知结果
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
    """**同步**把通知写进 IM outbox（调用方在没有事件循环的线程里时用）。

    与 `notify_user` 共用 active_targets / payload / out_track_id 口径，只是把
    「入队」这一步同步做掉，投递仍交给 outbox 消费进程。返回是否至少入队一行；
    没有任何可用安装（no_binding）也算入队（落 failed 行，运维可见），返回 True。

    repo_key / issue_number / issue_title / event_url：卡片字段与深链按钮的上下文
    （同步调用方同样要能带仓库/Issue/事件链接，例如交接异常告警）。
    """
    from src.domains.runtime.im import outbox as OB

    uid = norm_uid(user_id or 0)   # UUID 原样保留，禁止裸 int()（Issue #3510）
    if not uid:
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
    # 归属库解析统一由 outbox._conn() 负责（表归 mgmt：三库拓扑走归属库，单库走进程库）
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
    """fire-and-forget（调用方不等待通知发送，不阻塞主流程）。

    返回是否真的产生了一次通知动作（调度成功或入队成功）：UUID/数字账号均经
    ``norm_uid`` 归一（Issue #3510：UUID 原样保留、禁止裸 int()，无有效 uid 返回
    ``False``）；无运行中事件循环时同步入队（Issue #3469 复审 P1），不再静默
    skip 却对外报成功。
    """
    uid = norm_uid(user_id or 0)      # UUID 原样保留，禁止裸 int()（Issue #3510）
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
        except Exception as e:            # 通知失败不得冒泡打断调用方
            log.warning("[im-notify] task failed kind=%s user=%s: %s", kind, uid, e)

    task.add_done_callback(_done)
    return True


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
    """把一条通知模板写入任务会话（唯一实现，Issue #6139）。

    与旧三协程逐字对齐：
    - task：标题 + 仓库 + 「去任务中心查看」指引（不含正文，上下文由建会话预写）；
    - awaiting / pending_review：标题 + 仓库 +（Issue 标题）+ 正文。
    返回是否成功写入（无 conv_id / 未知 kind → False）。
    """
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
    """按 repo/issue 解析归属用户后扇出（auto-finalize / review-pass 等路径用）。

    ``fields`` / ``attempt``：结构化告警的业务字段与「连续 N 次」计数（Issue #5425）。
    字段随 outbox payload 落库（``_PAYLOAD_KEYS.card_fields``），进程内投递与跨进程
    重投都由 ``build_cards_from_payload`` 重建，不会因为异步消费者拿不到入参而丢卡片字段。
    ``issue_title``：调用方显式传入的标题优先（Issue #5453 停滞卡片），缺省回退
    归属解析时拿到的 Issue 标题——两者都没有时卡片跳标题字段。
    ``event_key`` / ``stage`` / ``stalled_minutes`` / ``reason`` / ``question_text`` /
    ``retry_url``：Issue #5453 停滞 episode 幂等键与停滞卡片四要素。
    ``pr_titles``（Issue #6139）：待澄清/待审核/失败通知的卡片要说清「哪个 PR」，
    缺省为空，既有调用方行为不变。
    ``dedupe``（Issue #6139 QA）：透传防抖开关；返回「是否真正产生一次通知动作」
    （无归属人/未入队 → False），供失败终态通知据此决定是否落「已通知」标记
    （投递失败必须保留可重试）。
    """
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
    """统一通知入口（异步版，Issue #6139）：写会话模板 + 扇出到用户全部渠道。

    三族通知（task / awaiting / pending_review）共用这一份实现：模板写入统一走
    ``_write_conv_note``，扇出统一走 ``notify_user``，降级口径由调用方一处维护。
    ``user_id`` 缺省时按 repo/issue 解析归属；显式传入（已知收件人）时不再重复解析。
    """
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
    """向仓库绑定的 IM 群推送通知（Issue #2432：流水线失败通知走飞书群）。

    仅入队 outbox（同步、轻量、异常不上抛），实际发送由 IM outbox 消费者异步完成
    ——通知失败不影响调用方（流水线终态写入）主流程。
    Issue #2432 范围仅飞书：只处理 ``im_provider='feishu'`` 且 ``notify_enabled=1``
    （通知开关，/notify off 后不再推送）的群绑定；并按绑定 ``im_app_id`` 选择安装。
    ``discriminator`` 区分同一需求同一节点的不同失败周期，避免跨周期被 outbox 幂等吞掉。

    返回 {"queued": int, "reason": str}；无群绑定 / 无活跃安装时 queued=0。
    """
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
            # 群绑定的 im_app_id 是发送该群的 bot；按它过滤安装，避免同仓库多 bot 时用错 app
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
           "stats", "issue_url", "resolve_engine", "set_running_app"]
