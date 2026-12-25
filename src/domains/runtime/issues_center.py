"""需求中心（Issues Center）领域逻辑（issues_center）。

从 src/domains/runtime/routes/tasks.py 拆分（tasks-module-refactor-and-task-id-disambiguation-design.md）：
- issue 建档/状态流转/VCS 创建/附件/任务对话/平台映射/需求列表查询等「需求中心」领域函数集中于此，
- routes/tasks.py 只保留「执行实例」动作（complete/current），其他路由与业务模块均从本模块导入，
- 本模块为叶子：**不得 import routes.tasks / routes.issues**（防环形依赖）。

P1 模块归位：issue / events / agent_tasks 属 runtime 域数据，实现自 src/api/ 迁入
src/domains/runtime/；旧路径 src/domains/runtime/issues_center.py 保留 sys.modules 别名
（import / monkeypatch / 属性赋值作用在同一模块对象上）。
"""

import asyncio

import contextlib

import json

import os

import re

import threading

import time

from datetime import datetime

from fastapi import Depends, HTTPException, Query, Request

from pydantic import BaseModel, Field, field_validator

from src.api.deps import get_current_user_or_api_key
from src.api.auth_caps import is_api_key, is_internal

from src.kernel.time_utils import normalize_event_time

from src.kernel.issue_ident import (SYNTHETIC_CARD_STAGE, card_stage_for_new_issue,
                                  is_actionable_issue_number, is_synthetic_card_ident,
                                  native_issue_number, synthetic_card_kind,
                                  synthetic_card_ref)

from src.kernel.config import log, WORKSPACE_DIR

# 纯读游标：三库自有 DSN 下走独立连接，不陪跑进程级 db_lock（见 db_read.py 说明）。
from src.domains.runtime.db_read import runtime_read
from src.domains.runtime import issues_center_repo as _issue_repo

from src.kernel import task_conversation_metrics
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
from src.api.pipeline_constants import (
    DEDUP_TERMINAL_ISSUE_STATUSES, DEDUP_TERMINAL_TASK_STATUSES,
    FAILED_ISSUE_STATUS, PAUSED_ISSUE_STATUSES, RESUMABLE_ISSUE_STATUSES)
from src.domains.runtime.im.notify import PR_TITLE_FIELDS_MAX as _NOTIFY_PR_TITLE_FIELDS_MAX

# Issue #4238：failed 状态在 SQL IN 子句中的单源派生，避免字面量在多处散落漂移。
# 可被「关闭 / 组织聚合 / 末节点收口」推进的来源状态（常规运行态 + 暂停态 + 待审核 + 失败）。
_PROGRESS_SOURCE_STATUSES = (
    "active", "processing", "awaiting_input", "pending_review", FAILED_ISSUE_STATUS)

# 用户显式确认完成时可一并收敛的既有状态：可续期集合去掉失败态（与
# terminal_disposition 的可关闭口径同源），避免调用方各自手写「只补 pending_review」
# 而漏掉 awaiting_input，留下 status 不收敛、stage 被推进到 done 的错位。
CONFIRMABLE_ISSUE_STATUSES = tuple(
    s for s in RESUMABLE_ISSUE_STATUSES if s != FAILED_ISSUE_STATUS)
_DONE_STAGE_INCONSISTENT_STATUSES = ("pending_review",) + tuple(PAUSED_ISSUE_STATUSES)
_RESUME_FALLBACK_STAGES = ("awaiting_input", "pending_review", "done")
_PROGRESS_SOURCE_SQL = ",".join(f"'{s}'" for s in _PROGRESS_SOURCE_STATUSES)
# 末节点收口（finalize_issue_to_pending_review）来源：不含已在 pending_review 的单。
_FINALIZE_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES if s != "pending_review")
_FINALIZE_SOURCE_SQL = ",".join(f"'{s}'" for s in _FINALIZE_SOURCE_STATUSES)
# 无其它在跑节点时的收口来源（待审核 / 人工关闭）。
_ACTIVE_OR_FAILED_SQL = f"'active','processing','{FAILED_ISSUE_STATUS}'"
# 待审核通知正文的显示截断点（不是持久化契约：events.result 落库不截断）。取值沿用
# 仓库对事件摘要类字段的既有口径——`src/domains/runtime/event_store.py` 的
# `mark_event_superseded` 把事件 `result` 摘要按 200 截（本项目既有记录）。目标渠道卡片
# 的真实字数限额仍未取证，超长只在此截断并加省略号。
_FINALIZE_REVIEW_SUMMARY_MAX_CHARS = 200
# Issue #5304：从常规运行态单源派生，避免 "active"/"processing" 字面量在多处散落。
# 仅收窄为 active/processing：awaiting_input 表示「等用户输入」，合并事件不得替用户
# 消化澄清点；纳入会与 #1573「awaiting_input 不恢复、stage 仍推进」契约及 plan.md
# 「仅命中 active/processing」冲突，并在 stage=qa 下被 #1573 立即拉回 processing。
_PR_MERGED_WRITEBACK_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES
    if s in ("active", "processing"))
_ISSUE_TERMINAL_STATUSES = ("completed", "cancelled")


class _OwnedCursor:
    """自带连接的游标：close 时把连接一并关掉（每次查询独立建连的收尾）。"""

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _DomainDbProxy:
    """把 `db.cursor()` / `db.commit()` 代理到 runtime 域连接。

    需求中心的 issue / issue_state / events / agent_tasks 都在 runtime 域，但该路由由
    mgmt 进程服务。三库模式下 mgmt 进程的主库是本域库，直连进程库会撞「表不存在」；
    这里按域取连接（own DSN 优先，单库回落进程库），写路径仍应走 runtime public 原语。
    """

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        # 本进程主库已经是 runtime 库时直接用主库：session_manager.db 是成熟的
        # MySQL 兼容层（方言翻译 + 连接池），换轻量连接只会引入方言差异。
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("runtime"):
            # 每次取一条独立连接：共享连接绑线程，跨线程复用会 InterfaceError(0, '')
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        # 必须与 cursor() 的取连接分支一致：runtime 域进程走 session_manager.db 的
        # autocommit=False 线程级连接，这里若 return None 会让写事务一直悬着——行锁不释放、
        # 新写入的行（如 enqueue 的任务）对其它连接不可见，随后任何 rollback 直接丢掉。
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("runtime"):
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_rt_db = _DomainDbProxy()


from src.kernel.session_manager import db, db_lock, get_chat_config, create_conversation, add_message
from src.kernel.db_lock_metrics import foreground_lock_budget


def resolve_issue_card_ids(repo_key: str, issue_number) -> dict:
    """Issue #3944：`(repo_key, issue_number)` → 内部需求卡片 id 的稳定唯一选取口径。

    背景：历史版本（2026-10-06 幂等修复前）同一 `(repo_key, issue_number)` 可能
    残留多行 `issue` 记录——多数据域部署下两会话各自 SELECT 无 ORDER BY，解析出
    不同主键且互不可见（runtime A/B 5228/18827 互 404）。本函数给出**同域稳定
    口径**：`ORDER BY id` 取最小 id（= 首次建档行为权威行），并暴露重复情况，
    让「重复记录」从隐性漂移变成可检测信号。该函数是全仓唯一读侧选取口径：
    event_pipeline / routes.tasks 等读点复用本函数，不得各自写 `LIMIT 1` 或
    `ORDER BY id DESC`。

    返回语义（docs/issue-3944 与 help/api/11-issues.md 同口径）：
    - 唯一行 → `{"issue_id": <id>, "duplicate_card_count": 0, "duplicate_card_ids": []}`
    - 多行   → 最小 id 为权威行；`duplicate_card_count = len(rows) - 1`（除权威行外的
      重复行数）；`duplicate_card_ids = rows[1:]`（**仅重复行 id，不含权威行**，
      故 `len(duplicate_card_ids) == duplicate_card_count`）
    - 无行   → `{"issue_id": None, "duplicate_card_count": 0, "duplicate_card_ids": []}`

    只读、不收敛数据（历史去重迁移属发布流程，sre 协同，见 Spec 风险表）。
    issue_number 允许 str（D105 字符串 ident 透传口径，由调用方负责归一）。

    查询异常口径（#3944 复审 Standards#4，刻意吞掉、与仓库惯例一致）：异常时
    log.warning 留痕并返回与「无行」相同的三态空结果——重复行检测信号仅在查询
    成功时成立，DB 故障不会升级为调用方 500（读侧诊断路径 fail-open）。
    """
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key)
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT id FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id",
                (rk, issue_number),
            )
            rows = [r[0] for r in c.fetchall()]
    except Exception as e:
        log.warning(f"resolve_issue_card_ids: query failed repo={rk} issue_number={issue_number}: {e}")
        return {"issue_id": None, "duplicate_card_count": 0, "duplicate_card_ids": []}
    if not rows:
        return {"issue_id": None, "duplicate_card_count": 0, "duplicate_card_ids": []}
    return {
        "issue_id": rows[0],
        "duplicate_card_count": len(rows) - 1,
        "duplicate_card_ids": list(rows[1:]),
    }

def _require_session_repo_token(request: Request, repo_key: str, *, scene=None) -> dict:
    """notify 等 agent 动作端点鉴权：仅接受 `tk_` 会话 token；**作用域按场景判定**。

    2026-11-22（#3713/#1946 收口）：原实现要求 `token.repo_key == 目标仓` 严格相等，
    于是 chat 的伪作用域（`chat:<user_id>`）与跨仓下派永远 403 —— 现场表现为
    「tasks notify 会话 token 仓库作用域不匹配」。现在改走 `scene_policy`：
      · TASK_NOTIFY（默认）：task_plane —— 跨仓/伪作用域需「会话用户对目标仓有可见权」；
      · 其它场景（如自省类）仍 repo_bound，同仓才能过。
    不在本函数里再写作用域规则：场景 → 规则全部在策略表。
    """
    from src.kernel.auth_sdk.auth_token import verify_session_token
    from src.kernel.scene_policy import Scene, decide

    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    if not token:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需会话 token（tk_）"})
    info = verify_session_token(token)
    if not info:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "会话 token 无效"})

    def _visible(target: str) -> bool:
        """会话用户对目标仓是否有可见权（跨仓/伪作用域的唯一放行依据）。

        能力由宿主域提供：`mgmt.public.user_can_access_repo`。runtime 不自己连托管仓库表
        —— 3库4进程下 mgmt 库不在本进程，契约内部按
        GRAPE_DSN_MGMT 路由（db_registry），这样单库/三库拓扑都不用改调用点。
        """
        from src.domains.mgmt.public import user_can_access_repo

        return user_can_access_repo(info.get("user_id"), target)

    _decision = decide(scene or Scene.TASK_NOTIFY, info.get("repo_key") or "", repo_key,
                       access_check=_visible)
    if not _decision.ok:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": _decision.code,
            "message": f"会话 token 无权执行该操作（{_decision.message}）"})
    return info

class TaskNotifyBody(BaseModel):
    assignee: str = ""
    repo_key: str = ""
    issue_number: int | str = 0
    task_description: str = ""

# Issue #7155：clarification questions 的入口归一化——字符串与字符串数组都收，
# 统一拼成单个字符串后落库/写会话/发卡片（下游按字符串消费，见
# declare_issue_awaiting_input）。数组按换行拼接并丢弃空白项；空数组/全空白
# 归一为空串，由调用方按必填拒绝；非字符串元素拒绝并给出可读格式示例。
_AWAITING_QUESTIONS_HINT = (
    'questions 需为字符串或字符串数组，例如 {"questions": ["问题1", "问题2"]} '
    '或 {"questions": "问题1；问题2"}')


def normalize_awaiting_questions(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        if any(not isinstance(item, str) for item in value):
            raise ValueError(_AWAITING_QUESTIONS_HINT)
        return "\n".join(item.strip() for item in value if item.strip())
    raise ValueError(_AWAITING_QUESTIONS_HINT)


class TaskAwaitingInputBody(BaseModel):
    questions: str | list[str] = Field(
        "",
        title="Questions",
        description='Clarification questions; accepts a string or a string array '
                    '(array items are joined into one string, blank items dropped). '
                    'e.g. {"questions": ["问题1", "问题2"]} or '
                    '{"questions": "问题1；问题2"} (Issue #7155).',
        examples=[["问题1", "问题2"], "问题1；问题2"],
    )
    reason: str = ""
    # Issue #667：卡片 id 缺行时的兜底解析——GitCode 侧 Issue number（会话仓库作用域内），
    # 服务端据此复用/补建内部需求卡行，避免同步缺口导致 404 阻断澄清流程。
    # （S75：字符串 ident 平台合法，int | str 原生保形）
    issue_number: int | str = 0

    @field_validator("questions", mode="before")
    @classmethod
    def _normalize_questions(cls, v):
        return normalize_awaiting_questions(v)

class TaskPendingReviewBody(BaseModel):
    review_points: str = ""
    references: str = ""
    # Issue #3593：PR 订阅场景可选场景 id（API-only；多个场景订阅同一 PR 时消歧）；
    # 真实 Issue 路径忽略本字段，缺省取该 PR 最新订阅票据。
    scene_id: str = ""
    # Issue #3593（QA 复审）：显式 PR 标识（API-only）——非 CLI 调用可用专用字段声明
    # PR 维度，无需依赖纯数字 issue_id 的「PR 号 vs 真实卡片主键」歧义；仍要求与路径
    # 数字一致，且会话任务属于同一 PR。
    pr_number: int = 0

class TaskCloseBody(BaseModel):
    repo_key: str = ""
    issue_number: int | str = 0

# ===== 归属解析缓存（Issue #6125）=====
# 归因是每条 webhook 的热路径，而 #6125 之前 um 两跳读**整段在 db_lock 临界区内**：
# 未映射的高频推送方每条事件都在全局锁内往返。现在：
#   · 读路径（身份域 / um 两跳）**全部在锁外**执行；
#   · 进程内负缓存（TTL 60s）：同一 (provider, login, repo) 二次 miss 不再读库、不再写台账；
#   · 进程内正缓存（TTL 300s）：命中结果直接复用（映射变更由认领/回填与 TTL 收敛）。
# 缓存键是 (provider, login.lower(), repo_key)，不进任何 label（用户名无界基数）。
# 缓存键必须带 repo_key：bot actor 归属与待认领台账都按仓判定，只用 (provider, login)
# 会让某仓的 miss 在 TTL 内压掉另一仓的 bot 命中、并漏写该仓台账。
#: TTL 数值来源见 docs/issue-6125/pending-values.md（<undecided>：缺 miss/hit 率与
#: 「映射变更到必须收敛」的最长可接受时间实测，未测前仅作经验默认值）。
_ATTRIBUTION_NEG_TTL_SEC = 60.0
_ATTRIBUTION_POS_TTL_SEC = 300.0
#: 缓存条目上限（防御：随机登录名噪声打满内存；超限整表清空，语义等价于全过期）
#: 数值来源：限额类数值，当前仅有防御性经验默认值；实测（进程常驻内存增量 vs
#: 登录名基数峰值）未定，故按 env 可覆盖，并在 docs/issue-6125/pending-values.md
#: 登记为 <undecided>——未测前不把它当"最终值"。
_ATTRIBUTION_CACHE_MAX = max(1, int(os.environ.get("GRAPE_ATTRIBUTION_CACHE_MAX", "4096")))
_ATTRIBUTION_CACHE_LOCK = threading.Lock()
_ATTRIBUTION_POS: dict[tuple, tuple] = {}   # key -> (expire_at, uid, outcome)
_ATTRIBUTION_NEG: dict[tuple, float] = {}   # key -> expire_at


def _attribution_cache_key(provider: str, login: str, repo_key: str = "") -> tuple:
    return (str(provider or "").lower(), str(login or "").strip().lower(),
            str(repo_key or "").strip().lower())


def _attribution_cache_lookup(key: tuple) -> tuple[str, object, str]:
    """返回 ('pos', uid, outcome) / ('neg', None, 'miss') / ('', None, '')。"""
    now = time.monotonic()
    with _ATTRIBUTION_CACHE_LOCK:
        pos = _ATTRIBUTION_POS.get(key)
        if pos is not None:
            if pos[0] > now:
                return "pos", pos[1], pos[2]
            _ATTRIBUTION_POS.pop(key, None)
        neg = _ATTRIBUTION_NEG.get(key)
        if neg is not None:
            if neg > now:
                return "neg", None, "miss"
            _ATTRIBUTION_NEG.pop(key, None)
    return "", None, ""


def _attribution_cache_store_hit(key: tuple, uid, outcome: str) -> None:
    now = time.monotonic()
    with _ATTRIBUTION_CACHE_LOCK:
        _ATTRIBUTION_NEG.pop(key, None)
        if len(_ATTRIBUTION_POS) >= _ATTRIBUTION_CACHE_MAX:
            _ATTRIBUTION_POS.clear()
        _ATTRIBUTION_POS[key] = (now + _ATTRIBUTION_POS_TTL_SEC, uid, outcome)


def _attribution_cache_store_miss(key: tuple) -> None:
    now = time.monotonic()
    with _ATTRIBUTION_CACHE_LOCK:
        _ATTRIBUTION_POS.pop(key, None)
        if len(_ATTRIBUTION_NEG) >= _ATTRIBUTION_CACHE_MAX:
            _ATTRIBUTION_NEG.clear()
        _ATTRIBUTION_NEG[key] = now + _ATTRIBUTION_NEG_TTL_SEC


def clear_attribution_cache() -> None:
    """清空归属解析缓存（测试用；也可在映射/身份批量变更后用于立即收敛）。"""
    with _ATTRIBUTION_CACHE_LOCK:
        _ATTRIBUTION_POS.clear()
        _ATTRIBUTION_NEG.clear()


def _attribution_provider(repo_key: str) -> str:
    """repo_key → provider（parse_repo_key 归一 + 小写口径；解析失败返回空串，不阻断归属）。

    Issue #6126：provider 名大小写差异（如 `GitCode:owner/repo`）此前会让身份域
    `external_identities.provider` 精确匹配与 um 列推导（`um_column_for_provider`
    白名单小写键）**双双 miss**——归一后缓存键 / 指标 label / 两跳查找 / miss 日志
    使用同一 provider 值（租户隔离按归一后的 provider 判定）。
    """
    try:
        from src.kernel.repo_key import parse_repo_key

        return (parse_repo_key(repo_key or "")[0] or "").strip().lower()
    except Exception:  # noqa: BLE001 - provider 只用于缓存键/指标 label
        return ""


def _normalize_attribution_login(login: str) -> str:
    """平台登录名归一（Issue #6126）：去首尾空白 + 大小写归一。

    现有平台卡（gitcode / github）登录名域均按大小写不敏感口径处理
    （`account_id_by_username_valid` / `account_id_by_platform_login` 同口径），
    归一值同时用于：缓存键、身份域与 um 两跳查找、miss 日志、待认领台账。
    原样值查询保留为兜底（Spec 风险表：归一化**仅扩大等价命中**，不改既有命中口径）。
    """
    return str(login or "").strip().lower()


def _record_attribution(outcome: str, provider: str, repo_key: str) -> None:
    """记一次归因结果（未安装指标时 no-op；绝不影响解析）。"""
    try:
        from src.kernel import user_attribution_metrics as _metrics

        _metrics.record(outcome, provider, repo_key)
    except Exception as _e:  # noqa: BLE001
        log.debug(f"_get_user_id_by_gitcode: attribution metric skipped: {_e}")


def _bot_actor_user_id(provider: str, login: str, repo_key: str):
    """actor 是本仓库/平台 bot 或内部自动账号时返回其 grape 账号 id（宿主主体）。

    bot 身份来源（Issue #6125，沿用 #3348/#4486 已确立口径）：
    1. `managed_repos.bot_username`（仓库级 bot 配置）；
    2. 平台 bot 行 / 全局 bot 名单（`get_global_bot_usernames_for`：
       先取 `grape_t_repo_platforms.bot_username`，再回落 meta 名单）。
    命中名单后按 `grape_accounts.username`（有效账号）反查 user_id —— 机器人账号自身
    触发的事件不再落到 `user_id=0`。名单为空/不含该登录名 → None（继续 miss 链）。

    Issue #6126：`gcw_*` 等内部自动登录名（GitCode OAuth 自动生成的平台
    automation/Agent 身份，`owner_display.INTERNAL_LOGIN_PREFIXES` 同一规则）——
    其**宿主主体**就是同名 grape 账号：名单未命中也先按账号域反查一次，
    解析不到才落显式 unknown（miss 链 + 台账），不再静默 0。
    """
    _login = str(login or "").strip().lower()
    if not _login:
        return None
    try:
        from src.domains.mgmt import public as _mgmt
        # #6126：内部自动登录名（gcw_*）→ 宿主主体（同名有效 grape 账号）
        from src.domains.runtime.pipeline.owner_display import INTERNAL_LOGIN_PREFIXES
        if _login.startswith(tuple(INTERNAL_LOGIN_PREFIXES)):
            _uid = _mgmt.account_id_by_username_valid_any(_login)
            if str(_uid or "").strip() not in ("", "0", "None"):
                return _uid
        _names: list[str] = []
        if repo_key:
            _repo_bot = _mgmt.repo_bot_username_any(repo_key)
            if _repo_bot:
                _names.append(_repo_bot)
        try:
            _names.extend(_mgmt.get_global_bot_usernames_for(provider) or [])
        except Exception as _ge:  # noqa: BLE001 - 名单不可读时只走仓库级
            log.debug(f"_get_user_id_by_gitcode: global bot names unavailable: {_ge}")
        for _name in _names:
            if not _name or str(_name).strip().lower() != _login:
                continue
            _uid = _mgmt.account_id_by_username_valid_any(_name)
            if str(_uid or "").strip() not in ("", "0", "None"):
                return _uid
        return None
    except Exception as _e:  # noqa: BLE001 - bot 解析失败按普通 miss 处理
        log.warning(f"_get_user_id_by_gitcode: bot actor resolution failed "
                    f"(user={login!r}, repo={repo_key!r}): {_e}")
        return None


def _claim_attribution_history(provider: str, login: str, repo_key: str, uid) -> None:
    """解析成功 → 认领该登录名的待认领台账并回填历史归属（锁外，台账无行即返回）。

    只在解析成功时触发（Spec：没有权威 user_id 就不猜归属）。第一次探针是主键前缀
    `SELECT 1 ... LIMIT 1`，无台账行时成本等同一次索引读；命中才进入分页回填（≤100/批）。

    Issue #6126 范围标注：**历史数据回填属另立单**（#6126 明确不做回填）；本调用为
    #6125 既有承载，#6126 验收只覆盖「未映射 → 显式 unknown」与归一化/日志字段，
    不覆盖回填行为本身。
    """
    try:
        from src.domains.mgmt.public import (backfill_from_pending,
                                             has_pending_attribution_any)

        if not has_pending_attribution_any(provider, login):
            return
        _filled = backfill_from_pending(uid, provider, login)
        _record_attribution("pending_claim", provider, repo_key)
        log.info(f"_get_user_id_by_gitcode: pending attribution claimed "
                 f"(user_id={uid}, login={login!r}, repo={repo_key!r}, backfilled={_filled})")
    except Exception as _e:  # noqa: BLE001 - 回填失败不影响本次解析结果
        log.warning(f"_get_user_id_by_gitcode: pending attribution claim failed "
                    f"(login={login!r}, repo={repo_key!r}): {_e}")


def _attribution_hit(key: tuple, uid, outcome: str, provider: str,
                     repo_key: str, login: str):
    """命中收尾：写正缓存 + 指标 + （必要时）认领回填。"""
    _attribution_cache_store_hit(key, uid, outcome)
    _record_attribution(outcome, provider, repo_key)
    _claim_attribution_history(provider, login, repo_key, uid)
    return uid


def _attribution_identity_lookup(provider: str, norm: str, login: str):
    """S51 身份优先归属：``external_identities`` 命中即权威（锁外读）。

    #6126：先归一值后原样值（同一归一值口径，空白/大小写 miss 在此消解）。
    返回命中 user_id；未命中返回 None；resolver 自身失败只留痕（回退 um 兜底行为不变）。
    """
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login
        for _probe in (norm, login) if norm != login else (norm,):
            _uid = resolve_user_id_by_platform_login(provider, _probe)
            if _uid:
                return _uid
    except Exception as _e:  # noqa: BLE001 - 回退 um 兜底行为不变
        # D33/S53：不吞——resolver 自身 SQL 失败有内部 log，但 import 级失败
        # 原先永久静默回退；留痕供排查
        log.warning(f"_get_user_id_by_gitcode: identity-first resolution failed "
                    f"(user={norm!r}, provider={provider!r}), falling back to um: {_e}")
    return None


def _attribution_um_lookup(provider: str, norm: str, login: str, repo_key: str):
    """um 两跳（D32 优先链）：返回 ``(user_id | None, failed)``。

    **锁外读**（#6125 根因之一是锁内往返；mgmt public 原语按拓扑自适应取连接，
    单库拓扑内部自带短锁，写路径不受影响）。

    ``failed=True`` 表示查询本身失败（#6126：真失败 ≠ 未映射）：调用方不落台账、
    不进负缓存，只记 other 指标。
    """
    try:
        from src.kernel.repo_key import um_column_for_provider
        from src.domains.mgmt import public as _mgmt_public_um
        # #6126：列由归一 provider 推导（provider 名大小写不再让 um 兜底被跳过）
        _col = um_column_for_provider(provider)
        # D39/S59：无 um 列平台（gitee 等）跳过兜底（不折叠查 gitcode_user，
        # 跨平台同名误命中消除；身份优先已在前，此处兜底 miss）
        if not _col:
            log.warning(f"_get_user_id_by_gitcode: provider has no um column, skip um fallback "
                        f"(user={norm!r}, provider={provider!r}, repo={repo_key!r})")
            return None, False
        # 优先链两跳都由 mgmt 域执行（列名经 owner 侧白名单校验）：
        # ① 登录账号存在且启用 ② 任意映射行；谓词/列序与原 SQL 逐字一致。
        # #6126：先归一值后原样值（两跳同值，身份域与 um 兜底口径一致）。
        for _probe in (norm, login) if norm != login else (norm,):
            _uid = _mgmt_public_um.mapping_user_id_preferring_account(_col, _probe)
            if _uid is None:
                _uid = _mgmt_public_um.mapping_user_id_by_column(_col, _probe)
            if _uid is not None:
                return _uid, False
        return None, False
    except Exception as e:  # noqa: BLE001 - 真失败要显式区分，不能当未映射
        # issue #6126：um 查询异常按失败收口：不落待认领台账、不进负缓存
        # （失败可能瞬时，重试语义保留），指标记 other（见 OUTCOMES 注释）。
        _record_attribution("other", provider, repo_key)
        log.warning(f"_get_user_id_by_gitcode: attribution query failed "
                    f"(true failure, NOT recorded as unmapped): login='{norm}', "
                    f"provider={provider!r}, repo={repo_key!r}: {e}")
        return None, True


def _attribution_record_miss(key: tuple, provider: str, norm: str, repo_key: str) -> None:
    """全 miss 收尾：负缓存 + miss 指标 + 待认领台账 + 显式 unknown 日志。

    返回值调用方仍落 ``None``（``user_id=0`` 兼容语义不变），这里只留痕/累计。
    """
    _attribution_cache_store_miss(key)
    _record_attribution("miss", provider, repo_key)
    try:
        from src.domains.mgmt.public import upsert_attribution_pending
        upsert_attribution_pending(provider, norm, repo_key)
    except Exception as _e:  # noqa: BLE001 - 台账写失败不阻断事件
        log.warning(f"_get_user_id_by_gitcode: pending ledger write failed "
                    f"(user={norm!r}, repo={repo_key!r}): {_e}")
    log.warning(f"_get_user_id_by_gitcode: gitcode_user='{norm}' not found in unified_user_mapping "
                f"— explicit unknown (unmapped login, not a query failure; provider={provider!r}, "
                f"repo={repo_key!r}); user_id will be 0, recorded in attribution_pending")


def _get_user_id_by_gitcode(gitcode_user: str, repo_key: str = "") -> int | None:
    """按平台用户名查 user_id（unified_user_mapping.user_id）。

    查找失败（未注册或异常）时记录 warning 日志，便于追溯（Issue #178）。
    优先返回「登录账号（grape_accounts）id」——unified_user_mapping 可能存在新旧双 id 映射
    （低 id 遗留 + grape_accounts id），若取到非登录 id 会导致 issue.user_id 与请求用户不符、
    「我的需求」按 user_id 过滤为空（issue-244 关联事故）。无登录账号时回退任意映射。

    FR-11.2: 按 repo_key 的 provider 分查对应列（gitcode_user / github_login），
    避免 OR 扫两列导致空串交叉命中。repo_key 为空时降级为 gitcode_user 查询（向后兼容）。
    M5/S51（D31）：身份优先——先按 external_identities（平台登录名权威域，
    协议无关）反查，命中即返回；未命中回退既有 um 名字域链（零危害：不迁
    数据不删表，注册名 ≠ 平台登录名错位在身份域天然消解）。

    Issue #6125（miss 不再永久丢号）：
    - 解析顺序不变（身份优先 → um 两跳），但**全部读在 db_lock 之外**（此前 um 段整段持锁）；
    - 全 miss 前先做 bot actor 判定（仓库/平台 bot 名单 → 该 bot 账号的归属）；
    - 仍 miss → 落「待认领台账」`grape_t_user_attribution_pending`（累计 miss，不自动建号、
      不引入 NULL，`user_id=0` 的兼容语义不变）+ 负缓存 TTL + `grape_user_attribution_total`；
    - 解析成功 → 若该登录名有台账行，认领并回填历史 `issue.user_id`（≤100/批）。

    Issue #6126（复核 #6125：区分「未映射」与「真失败」+ 归一化查找）：
    - provider 由 `parse_repo_key` 归一并小写；登录名 trim + 大小写归一（平台口径），
      身份域与 um 两跳使用**同一归一值**（原样值保留为兜底——仅扩大等价命中）；
    - um 查询异常 = **真失败**：不落台账、不进负缓存，指标记 other，日志带 provider +
      归一化登录名 + repo_key——与「未映射」的显式 unknown（台账 + miss 指标）分开；
    - `gcw_*` 内部自动登录名解析到宿主主体（同名有效 grape 账号），解析不到落显式 unknown；
    - miss 日志含 provider + 归一化登录名 + repo_key；历史数据回填属另立单范围（本单不做）。

    实现拆成三步（原 115 行长函数，CS1-01）：身份一跳 / um 两跳 / miss 收尾，
    均以模块级 helper 承载，主函数只保留顺序与提前返回。
    """
    if not gitcode_user:
        return None
    _login = str(gitcode_user).strip()
    if not _login:
        return None
    # Issue #6126：登录名归一（trim + 平台口径大小写）——缓存键 / 两跳查找 /
    # miss 日志 / 待认领台账使用同一归一值；原样值仅在归一未命中时兜底（仅扩大等价命中）。
    _norm = _normalize_attribution_login(_login)
    _provider = _attribution_provider(repo_key)
    _key = _attribution_cache_key(_provider, _norm, repo_key)

    # ① 进程内缓存（正/负）：命中即返回，不再读库 —— 锁内往返在此之前恒为 0
    _state, _cached_uid, _cached_outcome = _attribution_cache_lookup(_key)
    if _state == "pos":
        _record_attribution(_cached_outcome, _provider, repo_key)
        return _cached_uid
    if _state == "neg":
        # 负缓存期内不读库、不写台账（Spec 风险表：唯一键 upsert 已累计过一次）
        _record_attribution("miss", _provider, repo_key)
        return None

    # ② S51 身份优先归属：external_identities 命中即权威（锁外读）
    _uid = _attribution_identity_lookup(_provider, _norm, _login)
    if _uid:
        return _attribution_hit(_key, _uid, "identity_hit", _provider, repo_key, _norm)

    # ③ um 两跳（D32 优先链，锁外读）；真失败直接收口，不当「未映射」
    _uid, _failed = _attribution_um_lookup(_provider, _norm, _login, repo_key)
    if _uid is not None:
        return _attribution_hit(_key, _uid, "um_hit", _provider, repo_key, _norm)
    if _failed:
        return None

    # ④ bot actor：仓库/平台 bot 名单或 gcw_* 内部账号命中 → 宿主主体归属（不硬编码用户名）
    _bot_uid = _bot_actor_user_id(_provider, _norm, repo_key)
    if _bot_uid is not None:
        return _attribution_hit(_key, _bot_uid, "bot_hit", _provider, repo_key, _norm)

    # ⑤ 全 miss：显式 unknown（Issue #6126——未映射 ≠ 真失败，不静默 0）
    _attribution_record_miss(_key, _provider, _norm, repo_key)
    return None


def _get_feishu_open_id(gitcode_user: str, repo_key: str = "") -> str:
    """按平台用户名查飞书 open_id。

    FR-17.2: 有 repo_key 时按 provider 分查对应列；无则只查 gitcode_user（调用方从 grape_accounts.username 取值）。
    S54（D34）：身份优先——先经 external_identities 解析 user_id 再按 user_id 查
    open_id（um 平台列空/错位时通知不再静默丢失）；未命中回退 um 名字域（原路径）。
    """
    # S99/D74：S54 解析链（身份优先 → um 兜底）迁入 channel_directory，
    # 本函数保留薄包装（存量消费者不感知）
    from src.domains.runtime.im.channel_directory import resolve_open_id_for_login
    return resolve_open_id_for_login(gitcode_user, repo_key)


def _get_feishu_open_id_by_user_id(user_id: str) -> str:
    """按平台 user_id 查飞书 open_id（等用户状态通知的 open_id 定位）。

    A2A/流水线产生的需求卡 `assignee` 常为空（归属人由 user_id 承载），飞书 open_id 应随 user_id 查询，
    而非 GitCode 用户名（assignee），否则 assignee 为空时通知静默丢失（feishu-openid-by-user-id-design.md）。
    返回 open_id（空串=未配置/缺失）。
    """
    # S99/D74：实现迁入 channel_directory（薄包装）
    from src.domains.runtime.im.channel_directory import resolve_open_id_by_user
    return resolve_open_id_by_user(user_id)

def _get_gitcode_user_by_user_id(user_id, read_only: bool = False) -> str:
    """按 user_id 反查平台用户名（身份域优先：external_identities，按 provider 挑选）。

    Issue #1337: 建 issue 卡片时回填 created_by 用；查不到返回空串（归入「未归属」）。
    引擎侧 routes/tasks.py 仍调用本函数；D105 TEXT 化后哨兵为字符串口径
    （铁律⑬）：`user_id>0` 数值比较对 uuid 字符串会 TypeError/MySQL 恒假。

    P1-16 收口：原实现 `COALESCE(gitcode_user, github_login)` 把身份折叠成
    存量两列，gitee/gitlab/华为 得空串。现身份优先（external_identities.
    external_login），provider 优先序 = grape 账号 login_provider →
    平台卡目录顺序 → 其余绑定。um 平台列仅作无身份行时的兜底。

    read_only（Issue #7401）：请求只读路径（如 `/api/issues/mine`）传 True，身份、
    账号与 um 兜底全部走免锁只读通道，避免长事务持 ``db_lock`` 时把读请求排队。
    """
    uid = str(user_id or "")
    if uid in ("", "0", "None"):
        return ""
    # ① 身份域（权威）
    try:
        from src.domains.mgmt import public as _mgmt_public
        # A 批：平台登录名解析取"身份行 ∪ PAT 凭据域"（PAT 的 login 同样有效）
        _idents = [i for i in (_mgmt_public.list_platform_links(uid, read_only=read_only) or [])
                   if i.get("provider") and (i.get("external_login") or "").strip()]
        if _idents:
            try:
                _acct = (_mgmt_public.get_grape_account_by_id_read(uid) if read_only
                         else _mgmt_public.get_grape_account_by_id(uid)) or {}
                _login_provider = _acct.get("login_provider") or ""
            except Exception:
                _login_provider = ""
            try:
                from src.domains.runtime.vcs.platform_card import list_vcs_platforms
                _order = {p: n for n, p in enumerate(list_vcs_platforms())}
            except Exception:
                _order = {}
            _idents.sort(key=lambda i: (
                0 if i["provider"] == _login_provider else 1,
                _order.get(i["provider"], len(_order)),
            ))
            return (_idents[0].get("external_login") or "").strip()
    except Exception as e:
        log.warning(f"_get_gitcode_user_by_user_id({uid}) identity lookup failed: {e}")
    # ② um 平台列兜底（存量行；新平台无列）
    try:
        from src.domains.mgmt import public as _mgmt_public_login
        if read_only:
            return _mgmt_public_login.platform_login_by_user_id_any_read(uid)
        return _mgmt_public_login.platform_login_by_user_id_any(uid)
    except Exception as e:
        log.warning(f"_get_gitcode_user_by_user_id({uid}) failed: {e}")
        return ""

# Issue #4354：assignee/PR 订阅合成卡口径——判定与 stage 取值下沉 kernel.issue_ident
# 单一来源（`is_synthetic_card_ident` / `card_stage_for_new_issue`），issues_center、
# routes.tasks、runtime.public 与迁移共用，避免三处各写一份。
_SYNTHETIC_STAGE = SYNTHETIC_CARD_STAGE
_is_synthetic_ident = is_synthetic_card_ident
_synthetic_kind = synthetic_card_kind


def _stage_for_new_card(repo_key: str, issue_number, current_stage: str | None = None) -> str:
    """新卡落库 stage：合成卡固定 `synthetic/pr`，真实卡沿用当前阶段、缺省 `vod`。

    Issue #4354：原 INSERT 列清单不含 stage，列无有效默认值 → NULL，随后 /mine 出口
    逐行归一告警；显式写入消除根因。缺省沿用 `vod`（与 `issue.stage` 列默认值、
    #2111 出口归一值一致）；调用方已在锁外取到当前阶段时传 `current_stage` 复用，
    避免在 `db_lock` 内新增一次 `get_issue_stage` 查询。
    """
    if _is_synthetic_ident(issue_number):
        return _SYNTHETIC_STAGE
    if current_stage is None:
        try:
            from src.api.session_store import get_issue_stage
            _st = get_issue_stage(repo_key, f"#{issue_number}") or {}
            current_stage = str(_st.get("stage") or "").strip()
        except Exception as _e:  # noqa: BLE001 - 阶段解析失败不阻断建档
            log.debug(f"_stage_for_new_card: stage lookup skipped ({repo_key}#{issue_number}): {_e}")
            current_stage = ""
    return card_stage_for_new_issue(issue_number, current_stage)


def _ensure_assignee_task_card(user_id: str, assignee: str, repo_key: str, issue_number: int,
                               title: str, task_description: str) -> int | None:
    """为「指定 assignee + Issue」建/复用任务中心卡片（active）；区别于移除的 create，仅服务 notify 分配语义。

    2026-10-06：按 (repo_key, issue_number) 去重复用（任何状态），避免 awaiting/completed 卡导致 notify 另建新卡；
    复用卡时同步 assignee/user_id。
    """
    # 锁外先取 stage（remote 拓扑下 get_issue_stage 是一次 HTTP hop，不进 db_lock 临界区）。
    _new_stage = _stage_for_new_card(repo_key, issue_number)
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT id, assignee, user_id FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, issue_number)
        )
        row = c.fetchone()
        if row:
            card_id, _existing_asg, _existing_uid = row[0], row[1] or "", row[2] or 0
            if _existing_asg != assignee or (_existing_uid or 0) != (user_id or 0):
                c.execute("UPDATE issue SET assignee=?, user_id=? WHERE id=?", (assignee, user_id, card_id))
                _rt_db.commit()
            return card_id
        # Issue #1337-D：created_by 回填（多平台解耦口径——账号域 username，
        # 平台无关；weekly-10 版曾用 gitcode_user 反查，解耦后废弃）
        try:
            from src.domains.mgmt import public as _mgmt_public_cb
            _uid_cb = str(user_id or "").strip()
            _cb = ""
            if _uid_cb not in ("", "0"):
                # 账号名解析由 mgmt 域提供（grape_accounts 归 mgmt；口径仍是按 id 取 username）
                _cb = _mgmt_public_cb.account_username_by_id_any(_uid_cb)
        except Exception as _e:
            log.debug(f"_ensure_assignee_task_card: created_by lookup skipped: {_e}")
            _cb = ""
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, created_by) "
            "VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)",
            (user_id, assignee, repo_key, issue_number, title, task_description,
             _new_stage,
             _get_issue_subtask_mode(repo_key, issue_number), _get_issue_parent(repo_key, issue_number),
             _get_issue_parent_id(repo_key, issue_number), _cb or (assignee or ""))
        )
        _rt_db.commit()
        return c.lastrowid

def _build_task_conversation_title(issue_number: int, title: str = "") -> str:
    """生成任务会话标题：`Issue #N · {title}`（title 空回退 `Issue #N`）。

    与需求中心看板卡片标题风格一致；超长截断保护（title 部分上限 80 字符）。
    """
    _MAX_TITLE_LEN = 80
    clean_title = (title or "").strip()
    if clean_title:
        if len(clean_title) > _MAX_TITLE_LEN:
            clean_title = clean_title[:_MAX_TITLE_LEN]
        return f"Issue #{issue_number} · {clean_title}"
    return f"Issue #{issue_number}"

def _ensure_task_conversation(user_id: str, repo_key: str, issue_number: int,
                              title: str = "", description: str = "",
                              write_context_on_reuse: bool = False) -> str:
    """为任务查找/复用「Issue #N · {title}」对话（任务中心「去对话」入口）。

    - 复用：按业务键 (user_id, repo_key, issue_number, conv_type='task') 精确检索
      （不依赖「最近 N 条」窗口，Issue #4183）；仅旧格式 `Issue #N` 字符串回退
      仍走窗口扫描，保持存量升级的对外行为不变。
      write_context_on_reuse=True 时再次写入上下文消息（notify 语义：每次分配都刷上下文）
    - 存量升级：复用命中旧标题 `Issue #N` 的会话时刷新为新格式（不覆盖用户自定义标题）
    - 新建：create_conversation(conv_type="task") 并写入任务上下文消息。
    - 失败返回空串（不抛异常，旁路不影响任务建档）；1062 后仍查不到升级为可观测事件。
    """
    from src.kernel.session_manager import (
        get_user_conversations, get_conversation_by_repo_issue_type,
        update_conversation, ConversationDuplicateUnresolved,
    )
    conv_id = ""
    new_title = _build_task_conversation_title(issue_number, title)
    old_title = f"Issue #{issue_number}"
    try:
        matched = get_conversation_by_repo_issue_type(
            user_id, repo_key, issue_number, conv_type="task")
        if matched is None:
            # 旧格式 `Issue #N` 回退：仅此路径保留窗口扫描（存量标题升级语义不变）。
            for conv in get_user_conversations(user_id, repo_key=repo_key, limit=50):
                if conv.get("title") == old_title:
                    matched = conv
                    break
        if matched is not None:
            conv_id = matched["id"]
            update_conversation(conv_id, conv_type="task", issue_number=issue_number)
            if (matched.get("title") or "") == old_title:
                update_conversation(conv_id, title=new_title)
            if write_context_on_reuse:
                ctx_msg = _build_task_context_message(title, description, repo_key, issue_number)
                add_message(conv_id, "agent", ctx_msg)
        else:
            conv_id = create_conversation(user_id, repo_key, title=new_title,
                                          conv_type="task", issue_number=issue_number)
            try:
                ctx_msg = _build_task_context_message(title, description, repo_key, issue_number)
                add_message(conv_id, "agent", ctx_msg)
            except Exception as e:
                log.warning(f"Task conversation write context message failed: {e}")
    except ConversationDuplicateUnresolved as e:
        # Issue #4183：撞唯一键后按业务键仍查不到 = 数据不一致，必须可观测（计数 + error），
        # 不再静默成 WARNING；保留旁路语义（返回空串不阻断任务建档）。
        reason = task_conversation_metrics.observe_unresolved("duplicate_unresolved")
        log.error(f"Task conversation ensure unresolved after duplicate "
                  f"(reason={reason}, repo_key={repo_key}, issue_number={issue_number}, "
                  f"conv_type='task'): {e}")
        return ""
    except Exception as e:
        log.warning(f"Task conversation ensure failed: {e}")
        return ""
    return conv_id

def _resolve_issue_org_id(repo_key: str, explicit_org: str = "") -> str:
    """解析需求归属组织（issue-244-org-attribution-fix-design.md 方案 B）。

    - repo 关联需求（repo_key 非空）：org = `managed_repos.org_id`（仓库权威，单一来源），
      忽略调用方/请求上下文 org——requests 的 user.org_id 只作「查看过滤」，绝不作写库归属。
    - 组织级需求（未来，repo_key 为空且有 explicit_org）：org = 显式选定的组织，
      须由调用方先完成归属性校验（org_member/创建权限），本函数不代校验。
    - 无托管记录 / 无显式 org → 0（个人视图豁免 org 过滤，创建者仍可见）。
    """
    if repo_key:
        from src.domains.mgmt.public import get_org_id_by_repo_key
        org_id = get_org_id_by_repo_key(repo_key) or ""
        return "" if str(org_id) == "0" else str(org_id)  # D105-15：哨兵 0/'0' 统一 ''
    return explicit_org or ""


def ensure_issue_task(repo_key: str, issue_number: int, title: str = "",
                      description: str = "", assignee: str = "",
                      event_type: str = "",
                      subtask_mode: int = -1,
                      sender: str = "",
                      org_id: str = "",
                      owner_user_id: str = "",
                      creator: str = "",
                      no_dispatch: bool | None = None) -> int | None:
    """Issue 事件幂等建档（任务中心全覆盖，task-center-issue-coverage-design.md §3-A）。

    - assignee 优先 → 对应平台 user_id
    - assignee 为空 → issue_state 已存 assignee
    - 仍为空 → webhook 操作用户（sender，Issue #178：创建人应为操作用户而非 owner）
    - 最后降级 → 仓库 owner（+ warning 日志）
    - assignee/owner 未注册平台（无 unified_user_mapping）→ user_id=0 落库；
      任务中心 mine 查询 `user_id=? OR user_id=0` 展示（P2 拍板修订：展示，不隐藏）
      （Issue #6125：miss 同时落「待认领台账」并在该登录名后续解析成功时回填归属）
    - 幂等：同一 issue 已存在 active/processing 任务则复用（2026-09-03 修复#15：不再按 assignee 区分，
      防止 webhook 回声导致同一 issue 产生两个不同 assignee 的任务）
    - Issue #805：creator（创建人 login）落库 created_by；复用路径仅空值回填（幂等不覆盖），
      assignee 流转不改变创建人。
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    try:
        owner = split_owner_repo(repo_key)[0] or ""
    except Exception:
        owner = ""
    # Issue #49: assignee 为空时，优先从 issue_state 读取 assignee。
    # Issue #4354：同一次查询结果供建档 stage 复用（锁外取好），避免 db_lock 内再查一次。
    _stage_info = None
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
    except Exception:
        _stage_info = None
    if not assignee and _stage_info and _stage_info.get("assignee"):
        assignee = _stage_info["assignee"]
    # Issue #178: assignee 仍为空 → 使用 webhook 操作用户（sender），最后降级 owner
    if not assignee:
        if sender:
            assignee = sender
        else:
            assignee = owner or ""
            if owner:
                log.warning(f"ensure_issue_task: no assignee/sender for #{issue_number} repo={repo_key}, fallback to owner '{owner}'")
    target = assignee or owner or ""
    # 显式创建身份优先 > assignee/sender/owner 反查（issue-card-owner-attribution-fix-design.md）
    user_id = owner_user_id if str(owner_user_id or "") not in ("", "0") else (_get_user_id_by_gitcode(target, repo_key) if target else 0)
    if user_id is None:
        # 未注册平台用户 → user_id=0（保留原始 assignee 名字，不 fallback 到 owner）
        # Issue #6125：_get_user_id_by_gitcode 已在 miss 时把 (provider, 归一化 login, repo)
        # 写进 `grape_t_user_attribution_pending`（并在该登录名后续解析成功时认领）；
        # Issue #6126：这里的 0 是「显式 unknown（未映射）」——真失败（查询异常）在
        # 解析函数内部已按 other 收口，不与本分支混淆；mine 查询 `user_id=? OR user_id=0`
        # 兼容语义不变（历史回填属另立单，本单不做）。
        user_id = 0
    # org 归属 = 仓库托管组织（repo 关联需求的唯一权威，issue-244-org-attribution-fix-design.md 方案 B）。
    # 不再信任调用方传入的任意 org_id（如请求上下文 user.org_id），杜绝 #244 式串货漂移；
    # 调用方传入的 org_id 仅与仓库值比对，不一致时告警并校准为仓库值。
    from src.domains.mgmt.public import get_org_id_by_repo_key
    _repo_org = get_org_id_by_repo_key(repo_key) or ""
    if org_id and org_id != _repo_org:
        log.warning(f"ensure_issue_task: org drift rejected repo={repo_key} issue=#{issue_number} "
                    f"passed_org={org_id} → repo_org={_repo_org}")
    org_id = _repo_org
    with db_lock:
        c = _rt_db.cursor()
        # 幂等去重：同一平台 issue 唯一一张卡，任何状态都复用（2026-10-06 修复：
        # 此前仅复用 active/processing，awaiting_input/completed/cancelled 时后续事件会新增一行 → 重复卡片）
        c.execute(
            "SELECT id, conversation_id, status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, issue_number)
        )
        row = c.fetchone()
        if row:
            task_id = row[0]
            linked = row[1]
            _cur_st = row[2] or ""
            # 复用路径：已有行 org 与仓库托管 org 不一致（0/缺失/旧错误值）一律校准为仓库 org
            #（issue-244-org-attribution-fix-design.md：org 唯一权威 = managed_repos.org_id）
            if org_id:
                c.execute(
                    "UPDATE issue SET org_id=? WHERE id=? AND (org_id IS NULL OR org_id != ?)",
                    (org_id, task_id, org_id))
            if _cur_st == "cancelled":
                # Issue #1741：cancelled 是终态，迟到事件（issue_comment/a2a/agent 回调）不得复活，
                # 仅显式 POST /issues/{id}/resume 可恢复（避免取消后卡片重新回到待澄清列表）。
                log.info(f"ensure_issue_task: keep cancelled issue #{issue_number} repo={repo_key} "
                         f"(late event must not revive; resume endpoint only)")
            elif _cur_st == "failed":
                # Issue #4238：failed（失败待处置）同为保留态，迟到事件（issue_comment/a2a/
                # agent 回调）不得静默复活，仅显式重派成功或 POST /issues/{id}/resume 可恢复。
                log.info(f"ensure_issue_task: keep failed issue #{issue_number} repo={repo_key} "
                         f"(late event must not revive; redispatch/resume only)")
            elif _cur_st not in ("active", "processing", "pending_review"):
                # 复用终态/待澄清卡：重新武装为 active（继续在任务中心处理，避免另建新卡）
                # Issue #4063：pending_review 审核点只能由显式审核动作（review-pass /
                # review-reject / 置位内容变更）驱动，issue_comment 等非审核事件在此
                # 复用分支不得把在位审核点回落 active（否则 AC2 失败）。
                c.execute("UPDATE issue SET status='active', completed_reason=NULL, completed_at=NULL WHERE id=?",
                          (task_id,))
            if title:
                c.execute("UPDATE issue SET title=? WHERE id=?", (title, task_id))
            if subtask_mode >= 0:
                c.execute("UPDATE issue SET is_subtask_mode=? WHERE id=?", (subtask_mode, task_id))
            # 如果传入的 assignee 与现有不同，更新 assignee 并关闭旧 assignee 的任务
            # （#15 修复：复用已有任务时同步 assignee，防止 assignee 与新建 Issue 不匹配）
            _existing_assignee = ""
            _existing_user_id = 0
            try:
                c.execute("SELECT assignee, user_id FROM issue WHERE id=?", (task_id,))
                _r2 = c.fetchone()
                if _r2:
                    _existing_assignee = _r2[0] or ""
                    _existing_user_id = str(_r2[1] or "").strip()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")
            # 归属校准：现有值为空/0 或「默认/承载账号」且与解析值不一致 → 校准为解析值
            # （issue-card-owner-attribution-fix-design.md：只修 0 修不掉非 0 错误归属；
            #   D105 起 user_id 为 uuid 字符串，一律 str 归一后判定，int 混型不再命中哨兵）
            _DEFAULT_OWNER_UID = 1  # 默认/承载账号 id（可调；与历史「空 assignee 命中默认账号」现场一致）
            if (str(user_id or "").strip() not in ("", "0")
                    and _existing_user_id in ("", "0", str(_DEFAULT_OWNER_UID))
                    and _existing_user_id != str(user_id).strip()):
                c.execute("UPDATE issue SET user_id=? WHERE id=?", (user_id, task_id))
                log.info(f"ensure_issue_task: ownership calibrated issue #{issue_number} "
                         f"user_id {_existing_user_id}->{user_id}")
            if target and target != _existing_assignee:
                # Issue #827: 新 assignee 未注册平台（解析 user_id 为空/0）时保留已有非零归属，
                # 防止跨流水线/场景移交把创建人 user_id 清零（「我的需求」随之不可见）。
                # D105 起 user_id 为 uuid 字符串：一律 str 归一比较，不用数值大小判定。
                _resolved_uid = str(user_id or "").strip()
                _preserve_uid = user_id if _resolved_uid not in ("", "0") else (_existing_user_id or "0")
                c.execute("UPDATE issue SET assignee=?, user_id=? WHERE id=?", (target, _preserve_uid, task_id))
                try:
                    _close_other_assignee_tasks(repo_key, issue_number, keep_assignee=target)
                except Exception:
                    pass
            # Issue #805: 创建人幂等补写——仅 created_by 为空时回填，绝不覆盖已有创建人
            # Issue #827: creator 未提供时回退 sender（webhook 操作用户 = 真实创建人），
            # 保证空 created_by 仍能被回补；幂等语义不变（仍只填空值）。
            # 刻意不回退 assignee/target——责任人流转 ≠ 创建人，避免把归属误写成 assignee。
            _creator_val = (creator or "").strip() or (sender or "").strip()
            if _creator_val:
                c.execute(
                    "UPDATE issue SET created_by=? WHERE id=? AND (created_by IS NULL OR created_by='')",
                    (_creator_val, task_id))
            # Issue #6715：挂单/直发意图以本次建档为准写回，防复用旧卡残留标记。
            if no_dispatch is not None:
                c.execute("UPDATE issue SET no_dispatch=? WHERE id=?",
                          (1 if no_dispatch else 0, task_id))
            _rt_db.commit()
        else:
            if not title:
                title = _get_issue_title(repo_key, issue_number)
            if not description:
                description = f"{event_type or 'Issue'}：请在任务中心查看并处理。"
            _subtask_val = subtask_mode if subtask_mode >= 0 else _get_issue_subtask_mode(repo_key, issue_number)
            _parent_val = _get_issue_parent(repo_key, issue_number)
            # Issue #827: 创建人落库——creator 优先，缺失时回退 sender（webhook 操作用户）；
            # 不回退 assignee/target（责任人 ≠ 创建人），与 #805 创建人口径一致。
            _created_by_insert = (creator or "").strip() or (sender or "").strip()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, org_id, created_by, no_dispatch) "
                "VALUES (?,?,?,?,?,?,'active',?,?,?,?,?,?,?)",
                (user_id, target, repo_key, issue_number, title, description,
                 _stage_for_new_card(repo_key, issue_number,
                                     str((_stage_info or {}).get("stage") or "").strip()),
                 _subtask_val, _parent_val, _get_issue_parent_id(repo_key, issue_number), org_id,
                 _created_by_insert, 1 if no_dispatch else 0)
            )
            _rt_db.commit()
            task_id = c.lastrowid
            linked = None
    # 「去对话」配套：str(user_id or "") not in ("", "0") 且未关联对话时创建/复用 Issue 会话
    if str(user_id or "") not in ("", "0") and not linked:
        try:
            conv_id = _ensure_task_conversation(user_id, repo_key, issue_number, title, description)
            if conv_id:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("UPDATE issue SET conversation_id=? WHERE id=?", (conv_id, task_id))
                    _rt_db.commit()
        except Exception as e:
            log.warning(f"ensure_issue_task conversation link failed: {e}")
    return task_id

def close_issue_tasks(repo_key: str, issue_number: int) -> int:
    """webhook 兜底（P5）：Issue closed → 该 issue 所有 active/processing 任务进入 pending_review。

    Issue #51 修订：不再直接 completed，而是先设为 pending_review 等待开发者审核。
    只有 stage 已经是 done/pending_review 时才直接关闭。
    """
    from src.kernel.repo_key import to_repo_key
    from src.api.session_store import get_issue_stage, set_issue_stage
    repo_key = to_repo_key(repo_key)
    _issue_id = f"#{issue_number}"
    _stage_info = get_issue_stage(repo_key, _issue_id)
    _stage = (_stage_info or {}).get("stage", "") if _stage_info else ""
    # 人工闸（2026-11-17）：stage=done 只当「人推进的」才算开发者确认。
    # owner_agent 是落库的推进方：user/admin = 人；agent/pipeline/issue = 自动路径。
    _stage_owner = ((_stage_info or {}).get("owner_agent") or "").strip().lower()

    _promoted_review = 0    # 本次调用真实推进到 pending_review 的行数（#2419 通知触发判据）
    with db_lock:
        c = _rt_db.cursor()
        # 检查是否有 agent 正在 running
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running') LIMIT 1",
            (repo_key, _issue_id))
        _has_running = c.fetchone() is not None

        if _stage == "done" and _stage_owner in ("user", "admin"):
            # 只认人工推进的 done（Web 确认 / 管理员确认）→ directly completed
            c.execute(
                "UPDATE issue SET status='completed', completed_reason='issue_closed', completed_at=datetime('now') "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_PROGRESS_SOURCE_SQL})",
                (repo_key, issue_number)
            )
        elif _stage == "done":
            # stage=done 但推进方不是人（历史自动收尾残留 / 脏数据）→ 不结单，
            # 收口到待人工确认，等人工走 confirm-done。
            log.info(f"close_issue_tasks: stage=done by '{_stage_owner or 'unknown'}' is not "
                     f"human-driven, downgrade {repo_key}/#{issue_number} to pending_review")
            set_issue_stage(repo_key, _issue_id, "pending_review", "pipeline")
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number)
            )
        elif _stage == "pending_review":
            # Issue #85: stage=pending_review → 保持 pending_review，不自动 completed
            # 只将 active 任务推进到 pending_review（processing/awaiting_input 保持原状）
            c.execute(
                "UPDATE issue SET status='pending_review' "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number)
            )
            _promoted_review = c.rowcount
        elif not _has_running:
            # 还在 pipeline 流转中且无 agent 运行 → 设为 pending_review 等待开发者确认
            # Issue #85: 无 issue_state 记录（stage 为空）时也走此路径
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_ACTIVE_OR_FAILED_SQL})",
                (repo_key, issue_number)
            )
            _promoted_review = c.rowcount
            set_issue_stage(repo_key, _issue_id, "pending_review", "issue_closed")
        # else: 有 agent 在运行 → 不修改 stage，等 agent 完成后再判定
        _rt_db.commit()
        _affected = c.rowcount
    # Issue #4295：通知投递必须在 db_lock **之外**。maybe_notify_review_point_status
    # 内部要解析通知目标（issue 行 → conv 兜底建/复用 → open_id → 本人 bot ctx/api → cfg），
    # 属于"锁内做外部 IO + 多次 DB 往返"，会把前台请求的临界区越滚越大（顶到 99.9s）。
    # 状态判定与 UPDATE 仍全在锁内（_promoted_review/_affected 已在锁内定格）。
    if _promoted_review > 0:
        maybe_notify_review_point_status(
            repo_key, issue_number, "pending_review",
            "VCS Issue 已关闭，关联任务转入待审核，请确认是否完结")
    return _affected

def _close_other_assignee_tasks(repo_key: str, issue_number: int, keep_assignee: str) -> int:
    """换人：不再把需求标完成（reassigned 语义错位，见 reassign-takeover-no-complete-design.md）。

    单行模型（issue.(repo_key, issue_number) UNIQUE）下 assignee<>keep 基本不命中；
    责任转移由 _ensure_assignee_task_card 更新 assignee 承担。保持 no-op 幂等，不触碰需求状态。
    """
    return 0

def _close_issue_tasks_bot_takeover(repo_key: str, issue_number: int) -> int:
    """bot 接管：不把需求标完成（bot_takeover 语义错位，见 reassign-takeover-no-complete-design.md）。

    接管语义 = bot 自己继续处理，绝不完结需求：
    - stage='done'（本已终态）→ 早退不改状态（已完成的保持 completed，不翻回不重标）；
    - stage='pending_review' → 保持 pending_review；
    - 无 running agent 且活跃 → pending_review 等待开发者确认；
    - 有 agent 在 running → 不修改，等 agent 完成后再判定。
    """
    from src.api.session_store import get_issue_stage, set_issue_stage
    _issue_id = f"#{issue_number}"
    _stage_info = get_issue_stage(repo_key, _issue_id)
    _stage = (_stage_info or {}).get("stage", "") if _stage_info else ""

    _promoted_review = 0    # 本次调用真实推进到 pending_review 的行数（#2419 通知触发判据）
    # 检查是否有 agent 正在 running
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running') LIMIT 1",
            (repo_key, _issue_id))
        _has_running = c.fetchone() is not None

        if _stage == "done":
            # 本已终态：bot 接管不改变完成状态（防止重复完成 / 翻活已完成需求）
            return 0
        elif _stage == "pending_review":
            # Issue #85: stage=pending_review → 保持，不自动 completed
            c.execute(
                "UPDATE issue SET status='pending_review' "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number))
            _promoted_review = c.rowcount
        elif not _has_running:
            # 没有 agent 在运行 → 设为 pending_review（Issue #85: 同步 processing 任务）
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_ACTIVE_OR_FAILED_SQL})",
                (repo_key, issue_number))
            _promoted_review = c.rowcount
            set_issue_stage(repo_key, _issue_id, "pending_review", "bot_takeover")
        # else: 有 agent 在运行 → 不修改 stage，等 agent 完成后再判定
        _rt_db.commit()
        _affected = c.rowcount
    # Issue #4295：同 close_issue_tasks ——通知投递移出 db_lock（目标解析含多次 DB 往返
    # 与本人 bot 凭证解析，锁内执行等同把外部 IO 拉进临界区）。
    if _promoted_review > 0:
        maybe_notify_review_point_status(
            repo_key, issue_number, "pending_review",
            "任务已被 bot 接管并转入待审核，请确认后续处理方式")
    return _affected

# ===== Issue #4170：交付终态（PR merged + Issue closed）判定（单点，派发/复位共用）=====

TERMINAL_DELIVERY_SUPPRESS_REASON = "terminal_delivery_suppressed"


def _issue_has_merged_pr(repo_key: str, issue_number) -> bool:
    """承载 PR 合入证据：events 表中该 Issue 存在真实 ``pull_request_merged`` 事件。

    口径对齐 ``src.domains.mgmt.org_dispatch._pr_evidence``——合入判定只看 VCS 权威
    的 merge 事件，不猜 PR 状态。兼容 issue_id 带/不带 ``#`` 两种历史落库形态。
    查询异常返回 False（fail-open：读失败不得误抑制派发）。
    """
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND issue_id IN (?, ?) "
                "AND event_type='pull_request_merged' LIMIT 1",
                (repo_key, f"#{_num}", _num))
            return c.fetchone() is not None
    except Exception as _e:
        log.warning(f"terminal-check: merged PR evidence query failed "
                    f"{repo_key}/#{_num}: {_e}")
        return False


def _issue_repo_state_closed(repo_key: str, issue_number) -> bool:
    """Issue 仓库态是否 closed（VCS 权威读；无 token/查询失败返回 False 即 fail-open）。"""
    _num = native_issue_number(issue_number)
    if not _num:
        return False
    try:
        client = _pr_vcs_client(repo_key)
        if client is None:
            return False
        return client.get_issue_state(_num) == "closed"
    except Exception as _e:
        log.warning(f"terminal-check: issue state read failed {repo_key}/#{_num}: {_e}")
        return False


def is_issue_delivery_terminal(repo_key: str, issue_number) -> bool:
    """Issue 是否已达「交付终态」：承载 PR 已 merged **且** Issue 仓库态 closed（双条件）。

    单一判定点，供两处复用：
    - `event_pipeline` 的 ``issue_comment`` 派发守卫（终态仅记录、不派发）；
    - 本模块 ``_resume_issue_waiting`` 的 stage/task_status 复位抑制（终态不写回）。

    reopen 后仓库态变回 open → 脱离终态，守卫自然失效（无需单独 reopen 策略）。
    任一条件读不到/异常 → False（fail-open，宁放过不错杀在途单）。
    """
    try:
        if not _issue_has_merged_pr(repo_key, issue_number):
            return False
        return _issue_repo_state_closed(repo_key, issue_number)
    except Exception as _e:
        log.warning(f"terminal-check failed {repo_key}/#{issue_number}: {_e}")
        return False


def _issue_has_active_tasks(cursor, repo_key: str, issue_number) -> bool:
    """是否仍有在跑任务节点（queued/dispatched/running/pending_self_report）。"""
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    _ph = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    cursor.execute(
        "SELECT 1 FROM agent_tasks WHERE repo_key=? AND (issue_id=? OR issue_id=?) "
        f"AND status IN ({_ph}) LIMIT 1",
        (repo_key, f"#{issue_number}", str(issue_number), *ACTIVE_TASK_STATUSES))
    return cursor.fetchone() is not None


_pr_merged_recheck_scheduled: set = set()
_pr_merged_recheck_attempts: dict = {}
_pr_merged_recheck_lock = threading.Lock()


def _pr_merged_recheck_delay() -> int:
    # 来源=五源登记：本项目记录 docs/issue-5304/plan.md §数值登记（rationale 见该节）。
    try:
        return max(1, int(os.environ.get("GRAPE_PR_MERGED_RECHECK_DELAY", "30")))
    except Exception:
        return 30


def _pr_merged_recheck_max_attempts() -> int:
    # 来源=五源登记：本项目记录 docs/issue-5304/plan.md §数值登记（rationale 见该节）。
    try:
        return max(1, int(os.environ.get("GRAPE_PR_MERGED_RECHECK_MAX_ATTEMPTS", "10")))
    except Exception:
        return 10


def _notify_pr_merged_recheck_gave_up(repo_key: str, num, pr_number=0,
                                      attempts: int = 0) -> bool:
    """Issue #5304 复审：PR merged 延迟复查放弃时向 Issue 发可见告警。

    give up 后需求可能静默停留在 processing（在途节点迟迟不收口），此前只记
    warning，用户无从察觉。这里直投一条卡驱动评论，best-effort（失败只告警，
    不影响回写主流程）。
    """
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        from src.domains.runtime.pipeline.event_pipeline import post_issue_comment_ledgered
        from src.kernel.repo_key import from_repo_key
        token = get_repo_token_with_refresh(repo_key) or ""
        repo = from_repo_key(repo_key) or ""
        if not token or not repo:
            log.info(f"PR merged recheck: no token/repo for {repo_key}, skip give-up notify")
            return False
        return bool(post_issue_comment_ledgered(
            repo, str(num),
            f"[Coding Agent] ⚠️ 承载 PR #{int(pr_number or 0)} 已合入，但需求仍有"
            f"在途节点，自动回写待审核复查 {int(attempts)} 次后放弃；请人工确认需求状态。",
            token, repo_key=repo_key))
    except Exception as _e:
        log.warning(f"PR merged recheck: give-up notify failed {repo_key}/#{num}: {_e}")
        return False


def _schedule_pr_merged_recheck(repo_key: str, num, pr_number=0,
                                source: str = "pr_merged") -> None:
    """PR merged 回写因在途任务 noop 时安排延迟复查（有界重试）。

    PR merged 是一次性事件：若因在途任务 noop 就不再复查，需求会永久停在
    processing——在途节点结束后不会再触发第二次 merged 事件。延迟到在途任务
    大概率结束后重试；按 (repo, issue, pr) 去重，避免叠加多条 timer 链。
    """
    key = (repo_key, int(num), int(pr_number or 0))
    _give_up = False
    _max_attempts = _pr_merged_recheck_max_attempts()
    with _pr_merged_recheck_lock:
        if key in _pr_merged_recheck_scheduled:
            return
        attempt = _pr_merged_recheck_attempts.get(key, 0) + 1
        if attempt > _max_attempts:
            _pr_merged_recheck_attempts.pop(key, None)
            _give_up = True
            _attempt = attempt - 1
        else:
            _pr_merged_recheck_attempts[key] = attempt
            _pr_merged_recheck_scheduled.add(key)
    if _give_up:
        log.warning(f"PR merged recheck: give up {repo_key}/#{num} after "
                    f"{_attempt} attempts (still active)")
        # Issue #5304 复审：give up 不能只写日志——长流水线超过复查窗口后需求会
        # 静默停留在 processing，必须向 Issue 发可见告警请人工确认状态。
        _notify_pr_merged_recheck_gave_up(repo_key, num, pr_number, _attempt)
        return
    delay = _pr_merged_recheck_delay()

    def _run():
        with _pr_merged_recheck_lock:
            _pr_merged_recheck_scheduled.discard(key)
        try:
            res = writeback_issue_on_pr_merged(repo_key, f"#{num}", pr_number, source=source)
        except Exception as _e:
            res = f"noop:error:{_e}"
            log.warning(f"PR merged recheck failed {repo_key}/#{num}: {_e}")
        finally:
            # 仍在途时由本次 writeback 内部再排下一轮（attempt 已在 _attempts 记录）；
            # 其余结果（回写成功/终态/幂等/放弃）一律清理计数，停止复查。
            if res != "noop:active_task" or attempt >= _pr_merged_recheck_max_attempts():
                with _pr_merged_recheck_lock:
                    _pr_merged_recheck_attempts.pop(key, None)

    t = threading.Timer(delay, _run)
    t.daemon = True
    t.start()
    log.info(f"PR merged recheck: scheduled {repo_key}/#{num} "
             f"attempt={attempt}/{_pr_merged_recheck_max_attempts()} delay={delay}s")


def writeback_issue_on_pr_merged(repo_key: str, issue_ref, pr_number=0,
                                 source: str = "pr_merged") -> str:
    """Issue #5304：PR merged 事件自动回写关联需求单状态，消除人工 confirm-done 依赖。

    口径：
    - 仅真实 Issue（非 PR 订阅伪 ident）且 status ∈ {active, processing} 时迁移；
      `awaiting_input` 表示「等用户输入」，不纳入回写（维持 #1573 契约：awaiting_input
      不恢复、stage 仍推进），避免合并事件替用户消化澄清点；
    - 已 completed/cancelled → noop（终态不回退），已 pending_review → noop（幂等）；
    - 仍有在跑任务节点 → noop（避免把流水线在途单提前收口，交给正常节点流转）；
    - 复用域内单源 ``_set_issue_pending_review_with_prior`` 写入：``completed_reason``
      保持 NULL、补齐 review 快照，避免 UI/审计把「待审核」误读为有完成原因；
    - 不改 stage，保留 QA→SRE 派发链路（PR merged 若配置 SRE 仍可正常推进部署）。
    - 回写幂等：条件 UPDATE 只在源状态内命中，重复事件不重复写。

    返回 ``"pending_review"`` / ``"noop:<reason>"``。
    """
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        return "noop:not_issue"
    try:
        _defer_active = False
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                      (repo_key, num))
            row = c.fetchone()
            if not row:
                return "noop:no_issue_row"
            status = str(row[0] or "")
            if status in _ISSUE_TERMINAL_STATUSES:
                return "noop:terminal"
            if status == "pending_review":
                return "noop:pending_review"
            if status not in _PR_MERGED_WRITEBACK_SOURCE_STATUSES:
                return f"noop:status:{status or 'empty'}"
            if _issue_has_active_tasks(c, repo_key, num):
                _defer_active = True
        if _defer_active:
            # 在途节点会自然收口，但 merged 事件不会再来；延迟复查（锁外）保证
            # 在途结束后仍能自动回写，不再永久停在 processing。
            _schedule_pr_merged_recheck(repo_key, num, pr_number, source)
            return "noop:active_task"
        _review = (f"承载 PR #{pr_number} 已合入（{source}），需求状态已自动回写为待审核；"
                   f"确认无误后关闭。")
        _, final_status, changed = _set_issue_pending_review_with_prior(
            repo_key, num, review_points=_review)
        if changed:
            log.info(f"PR merged writeback: {repo_key}/#{num} -> {final_status or 'pending_review'} "
                     f"(pr=#{pr_number}, {_review})")
            return "pending_review"
        return f"noop:not_changed:{final_status or status}"
    except Exception as _e:
        log.warning(f"PR merged writeback failed {repo_key}/#{num}: {_e}")
        return f"noop:error:{_e}"


# 进入 pending_review 时可能写入的哨兵 owner_agent（非真实流水线节点）；
# resume 回落 stage 时不能直接采用，避免阶段取值非法。
_RESUME_STAGE_SENTINELS = ("", "bot_takeover", "issue_closed", "pending_review", "done")

def _resume_stage(owner_agent: str) -> str:
    """pending_review 恢复到哪个阶段：真实节点用 owner_agent，哨兵回落到默认首节点 issue。"""
    _owner = (owner_agent or "").strip()
    return "issue" if _owner in _RESUME_STAGE_SENTINELS else _owner

def _resume_stage_target(owner_agent: str) -> tuple[str, str]:
    """在途等待态回落的目标 stage 与保留的 owner。"""
    _owner = (owner_agent or "").strip()
    return _resume_stage(_owner), _owner

def _reconcile_fetch_candidates(limit: int, repo_key: str) -> list:
    """拉取 stage=done 但 status 仍在途的错位单候选行。"""
    _ph = ",".join("?" for _ in _DONE_STAGE_INCONSISTENT_STATUSES)
    _sql = (
        "SELECT repo_key, issue_number, status, owner_agent FROM issue "
        f"WHERE stage='done' AND status IN ({_ph}) "
    )
    _params: tuple = tuple(_DONE_STAGE_INCONSISTENT_STATUSES)
    if repo_key:
        _sql += "AND repo_key=? "
        _params += (repo_key,)
    _sql += "ORDER BY id LIMIT ?"
    _params += (int(limit),)
    try:
        with runtime_read(_rt_db) as c:
            c.execute(_sql, _params)
            return c.fetchall()
    except Exception as e:  # noqa: BLE001 - 自愈是旁路，失败不阻塞巡检
        log.warning(f"reconcile done-stage inconsistency: read failed: {e}")
        return []


def _reconcile_check_row(repo_key: str, issue_number: int) -> tuple[str, str] | None:
    """回读单行当前 status/stage；读取失败返回 None。"""
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _current = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 读失败跳过该行，下轮重试
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"recheck failed: {e}")
        return None
    return ((_current[0] if _current else "") or "").strip(), \
           ((_current[1] if _current else "") or "").strip()


def _reconcile_write_and_verify(repo_key: str, issue_number: int,
                                target: str, owner: str) -> bool:
    """写入 stage 并回读验证；成功返回 True。"""
    from src.api.session_store import set_issue_stage
    try:
        set_issue_stage(repo_key, f"#{issue_number}", target, owner)
    except Exception as e:  # noqa: BLE001 - 单行失败继续处理其余行
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"stage write failed: {e}")
        return False
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                "SELECT stage FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _row = c.fetchone()
        _written = ((_row[0] if _row else "") or "").strip()
    except Exception as e:  # noqa: BLE001 - 回读失败按未自愈处理，下轮重试
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"readback failed: {e}")
        return False
    if _written != target:
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"stage write did not apply (want={target}, got={_written or 'empty'})")
        return False
    return True


def reconcile_done_stage_inconsistency(limit: int = 500, repo_key: str = "") -> int:
    """巡检自愈：回落在途待人工/待审核却 stage=done 的错位单，返回实际回落行数。"""
    rows = _reconcile_fetch_candidates(limit, repo_key)
    if not rows:
        return 0
    healed = 0
    for _repo_key, issue_number, status, owner_agent in rows:
        if is_issue_delivery_terminal(_repo_key, issue_number):
            continue
        _checked = _reconcile_check_row(_repo_key, issue_number)
        if _checked is None:
            continue
        _cur_status, _cur_stage = _checked
        if _cur_status not in _DONE_STAGE_INCONSISTENT_STATUSES or _cur_stage != "done":
            continue
        _target, _owner = _resume_stage_target(owner_agent)
        if not _reconcile_write_and_verify(_repo_key, issue_number, _target, _owner):
            continue
        healed += 1
        log.warning(f"reconcile done-stage inconsistency: {_repo_key}/#{issue_number} "
                    f"status={status} stage=done → stage={_target} (owner={_owner or '-'})")
    return healed

def _resume_issue_rows(repo_key: str, issue_number: int, from_statuses: tuple,
                       new_stage: str = "", new_owner: str = "",
                       fallback_pending_review_stage: bool = False) -> tuple:
    """`from_statuses → processing` 的**唯一**状态迁移实现（幂等）。

    返回 ``(changed, stage, owner_agent)``：``stage``/``owner_agent`` 为翻转前读到的
    库内值，供调用方决定 stage 落点。Issue #2816 复审：``_resume_issue_waiting`` 与
    ``resume_issue_from_manual`` 曾各写一份 UPDATE，状态集合与 stage 策略各异；
    此处收敛为单源，两条入口只保留各自的 stage 策略差异。

    Issue #2816 复审（硬违规，MySQL `rowcount` 语义）：生产集群走 MySQL，PyMySQL
    未启用 ``CLIENT_FOUND_ROWS``，匹配但值未变的 UPDATE 返回 ``rowcount=0``。
    ``RESUMABLE_ISSUE_STATUSES`` 含 ``processing``，对已是 processing 的单执行
    new_carrier/reassign 时 UPDATE 匹配但值不变 → 旧实现误判未恢复并 409。这里在
    0 行时回读 status，若仍在 ``from_statuses``（尤其 processing）视为已恢复。

    复审（判断项，事务一致性）：状态翻转与 stage 落点在同一 ``db_lock``/事务内完成，
    避免先提交 status 再单独提交 stage；stage 写失败时不会留下「status=processing
    但 stage 仍旧」的中间态。
    """
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT stage, owner_agent FROM issue WHERE repo_key=? AND issue_number=?",
            (repo_key, issue_number))
        _row = c.fetchone()
        _stage = ((_row[0] if _row else "") or "").strip()
        _owner = ((_row[1] if _row else "") or "").strip()
        _ph = ",".join("?" * len(from_statuses))
        c.execute(
            f"UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
            f"WHERE repo_key=? AND issue_number=? AND status IN ({_ph})",
            (repo_key, issue_number, *from_statuses))
        _changed = c.rowcount > 0
        if not _changed:
            # MySQL 未启用 CLIENT_FOUND_ROWS：matched-but-unchanged → 0 行。
            # 回读当前 status，仍处于可恢复集合时按「已恢复」处理（幂等重试）。
            c.execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _again = c.fetchone()
            _cur = ((_again[0] if _again else "") or "").strip()
            if _cur in from_statuses:
                _changed = True
        if _changed:
            _target_stage = ""
            _target_owner = _owner
            if new_stage:
                _target_stage = new_stage
                _target_owner = new_owner or _owner
            elif fallback_pending_review_stage and _stage in _RESUME_FALLBACK_STAGES:
                # 等待澄清态（stage=awaiting_input）或 stage=done 恢复后阶段必须回到 owner
                # 节点：只翻 status 时阶段仍停在 awaiting_input/done，而 _STAGE_EVENT_AGENT_MAP
                # 没有 awaiting_input 列且 done 不分发评论。
                _target_stage, _target_owner = _resume_stage_target(_owner)
            if _target_stage:
                c.execute(
                    "UPDATE issue SET stage=?, owner_agent=? "
                    "WHERE repo_key=? AND issue_number=?",
                    (_target_stage, _target_owner, repo_key, issue_number))
        _rt_db.commit()
    return _changed, _stage, _owner


def _resume_issue_waiting(repo_key: str, issue_number: int,
                          preserve_review: bool = False) -> bool:
    """「等用户」双态恢复（幂等）：`awaiting_input / pending_review → processing`。

    供两条路径复用（issue-explicit-awaiting-input-api-design.md §3.6 / issue-pending-review-explicit-design.md §3.5）：
    - webhook `issue_comment` 自动恢复（非 bot 用户评论）；
    - `issues clarify` / Agent 显式续接。
    仅当 issue 正处于 `awaiting_input` 或 `pending_review` 时翻回，返回是否真正翻转（幂等、可观测）。

    Issue #1599（审核态漂移收敛）：翻转 status 时同步把 `stage=pending_review` 回落到
    `owner_agent`，避免库内 `status=processing` 但 `stage` 仍停在 pending_review，
    导致展示态继续显示「待审核」而 review-reject 必然 noop。

    Issue #2381：``preserve_review=True`` 表示本次是 redispatch 重放历史评论，不是新的
    用户输入，`pending_review` 审核点不得再次被消费（保留审核点，只恢复 awaiting_input）。

    Issue #2816 复审：状态迁移走 ``_resume_issue_rows`` 单源；仅真实翻转时才回落
    stage（``pending_review`` → ``_resume_stage(owner_agent)``）。

    Issue #4170：交付终态（PR merged + Issue closed）后评论不再复位审核点——
    终态直接短路，stage/task_status 均不写回（不把 pending_review 打回 processing）。
    """
    if is_issue_delivery_terminal(repo_key, issue_number):
        log.info(f"Issue waiting resume suppressed: {repo_key}/#{issue_number} "
                 f"delivery terminal (PR merged + issue closed), stage/task_status preserved")
        return False
    _from_statuses = ("awaiting_input",) if preserve_review else ("awaiting_input", "pending_review")
    try:
        _changed, _stage, _owner = _resume_issue_rows(
            repo_key, issue_number, _from_statuses,
            fallback_pending_review_stage=True)
        if _changed and _stage == "pending_review":
            # stage 已在 _resume_issue_rows 的同一事务内提交；这里只补 task.status
            # 同步（幂等，重复写同值不影响一致性）。
            try:
                from src.api.session_store import set_issue_stage
                _fallback_stage, _fallback_owner = _resume_stage_target(_owner)
                set_issue_stage(repo_key, f"#{issue_number}", _fallback_stage, _fallback_owner)
            except Exception as _se:
                log.warning(f"resume waiting: sync task status failed "
                            f"{repo_key}/#{issue_number}: {_se}")
        if _changed:
            log.info(f"Issue waiting resume: {repo_key}/#{issue_number} awaiting/pending_review → processing "
                     f"(preserve_review={preserve_review})")
        return _changed
    except Exception as _e:
        log.warning(f"resume issue from waiting failed {repo_key}/#{issue_number}: {_e}")
        return False


# Issue #5260：closed Issue 显式后续交办的回流豁免。``close_issue_tasks`` / VCS
# issue_closed 回流会把 Issue 置 completed(completed_reason='issue_closed') 或
# pending_review；一旦入口门禁按口径 A 放行了显式后续语义交办，这里把 Issue 拉回
# processing，避免下游流水线刚派发就被「交付终态」判定再次短路。
_CLOSED_FOLLOWUP_RESUME_STATUSES = (
    "awaiting_input", "pending_review", "completed", FAILED_ISSUE_STATUS,
)


def resume_issue_for_closed_followup(repo_key: str, issue_number,
                                     followup_source: str = "") -> bool:
    """Issue #5260：closed Issue 显式后续交办后恢复活动态（幂等）。

    与 ``_resume_issue_waiting`` 的差异：**显式绕过** ``is_issue_delivery_terminal``
    短路（交付终态 = PR merged + Issue closed），因为调用方已声明本次是合并后
    仍需继续的后续交办（复审/后续 PR）。仅迁移状态，不改 stage 归属；返回是否
    发生真实翻转。
    """
    num = native_issue_number(issue_number)
    if not (repo_key and num not in ("", None)):
        return False
    try:
        changed, _stage, _owner = _resume_issue_rows(
            repo_key, num, _CLOSED_FOLLOWUP_RESUME_STATUSES,
            fallback_pending_review_stage=True)
        if changed:
            log.info(f"Issue #5260: closed-followup reflow exempted "
                     f"{repo_key}/#{num} → processing (followup={followup_source or '-'})")
        return changed
    except Exception as exc:  # noqa: BLE001
        log.warning(f"resume closed-followup failed {repo_key}/#{num}: {exc}")
        return False

# 可被审核点置位覆盖的源状态（与旧 UPDATE 的 IN 集合严格一致）。
# Issue #4238：failed 与 finalize_issue_to_pending_review/_review_pass 的 SQL 口径对齐，
# 失败单据被迟到审核通过/审核点结算时可收口到 pending_review；直接复用同一份单源集合。
_PENDING_REVIEW_SOURCE_STATUSES = _FINALIZE_SOURCE_STATUSES

# 快照字段的唯一 SET 片段：首次置位与在位刷新共用，避免两处写列漂移。
_PENDING_REVIEW_SNAPSHOT_SET = "review_points=?, review_refs=?"


def _set_issue_pending_review_with_prior(repo_key: str, issue_number: int,
                                         review_points: str = "",
                                         references: str = "") -> tuple[str, str, bool]:
    """设置阶段审核点并回传「写入前状态 → 写后状态」对账三元组（Issue #4103）。

    返回 ``(prior_status, status, changed)``：

    - ``prior_status``：写入前在**同一事务/锁内**实读到的 issue.status（与
      ``issues status get`` 同源）；
    - ``status``：写后复读到的真实 issue.status（未写入时为当前实读值）；
    - ``changed``：**本次是否真实写入**（``cursor.rowcount > 0``）。首次置位、
      审核点内容变更均为 True；并发方抢先置位导致条件更新命中 0 行时必须保持
      False，通知也不得重复触发。

    Issue #4063/#6361：已在位（``pending_review``）时按 review_points/review_refs
    内容判断——内容等价（含都为空）→ 幂等短路零写入；内容变更（含库内快照为空、
    本次非空）→ 仅刷新快照，状态不迁移。#725 的重复提交幂等只覆盖内容等价。

    并发语义：源状态属于 ``active/processing/awaiting_input`` 时用**条件写入**
    （``WHERE status=prior_status``）把写入基线钉在读取值上；若读后又被并发事件
    改走，则条件更新不命中，不会覆盖新状态。
    """
    _prior = ""
    _content = (review_points or "").strip()
    _refs = (references or "").strip()
    try:
        with db_lock:
            c = _rt_db.cursor()
            _prior = _read_issue_status(repo_key, issue_number, c=c)
            c.execute(
                "SELECT review_points, review_refs FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _row = c.fetchone()
            if not _row:
                return "", "", False
            _stored = ((_row[0] if _row[0] is not None else "") or "").strip()
            _stored_refs = ((_row[1] if len(_row) > 1 and _row[1] is not None else "") or "").strip()
            _wrote = 0
            if _prior == "pending_review":
                if _stored == _content and _stored_refs == _refs:
                    return _prior, _prior, False
                c.execute(
                    "UPDATE issue SET " + _PENDING_REVIEW_SNAPSHOT_SET +
                    " WHERE repo_key=? AND issue_number=? AND status='pending_review'",
                    (_content, _refs, repo_key, issue_number))
                _wrote = c.rowcount
                _rt_db.commit()
            elif _prior in _PENDING_REVIEW_SOURCE_STATUSES:
                c.execute(
                    "UPDATE issue SET status='pending_review', completed_reason=NULL, completed_at=NULL, "
                    + _PENDING_REVIEW_SNAPSHOT_SET +
                    " WHERE repo_key=? AND issue_number=? AND status=?",
                    (_content, _refs, repo_key, issue_number, _prior))
                _wrote = c.rowcount
                _rt_db.commit()
            _status = _read_issue_status(repo_key, issue_number, c=c)
        _changed = _wrote > 0
        if _changed:
            log.info(f"Issue pending_review set: {repo_key}/#{issue_number} "
                     f"prior={_prior or '<empty>'} status={_status or '<empty>'}")
        return _prior, _status, _changed
    except Exception as _e:
        log.warning(f"set issue pending_review failed {repo_key}/#{issue_number}: {_e}")
        return _prior, _prior, False


def _set_issue_pending_review(repo_key: str, issue_number: int,
                              review_points: str = "", references: str = "") -> bool:
    """Agent 显式设置阶段审核点（幂等）：`active/processing/awaiting_input → pending_review`，不改 stage。

    Issue #4103：布尔返回保留给既有调用方；需要 prior/status 对账的入口改用
    ``_set_issue_pending_review_with_prior``。
    """
    _, _, _changed = _set_issue_pending_review_with_prior(
        repo_key, issue_number, review_points, references)
    return _changed


def ensure_pr_subscription_card(repo_key: str, issue_number, scene_id: str = "",
                                title: str = "", user_id=0, assignee: str = "") -> dict | None:
    """Issue #5246：为 PR-only（PR 无关联 Issue）任务建立/复用可写审核点载体（幂等）。

    PR 订阅伪 id（`#pr_<pr_num>_<scene_id>`）在 issue 表无行，pending-review 无处落点。
    这里建一张**最小需求卡片行**承载审核点态（复用 `issue.status`/`review_points`/
    `review_refs` 单源读回），issue_number 存伪 id 去掉 `#` 后的合成键（`pr_<pr_num>_<scene>`），
    stage 固定 `synthetic/pr` 标记隔离。真实数字 Issue 永不落入本函数（调用方先判伪 id）。

    幂等：已存在则直接复用（沿用其 status/review 快照，不重复插入）。
    失败返回 None（调用方按载体不可用显式失败，不静默降级）。
    """
    _num = str(issue_number or "").strip()
    if not _num or not _num.lower().startswith("pr_"):
        return None
    _cols = ("id, repo_key, issue_number, assignee, user_id, title, status, stage, owner_agent")
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT id, repo_key, issue_number, assignee, user_id, title, status, stage, owner_agent "
                "FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id ASC LIMIT 1",
                (repo_key, _num))
            row = c.fetchone()
            if row:
                return dict(zip(_cols.split(", "), row))
            _title = (title or "").strip() or f"PR #{_num.replace('pr_', '').split('_', 1)[0]}"
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "task_description, status, stage, scene_id) "
                "VALUES (?,?,?,?,?,?,'active',?,?)",
                (user_id or 0, assignee or "", repo_key, _num, _title, "",
                 SYNTHETIC_CARD_STAGE, scene_id or ""))
            _rt_db.commit()
            c.execute(
                "SELECT id, repo_key, issue_number, assignee, user_id, title, status, stage, owner_agent "
                "FROM issue WHERE id=?", (c.lastrowid,))
            row = c.fetchone()
            return dict(zip(_cols.split(", "), row)) if row else None
    except Exception as _e:
        log.warning(f"ensure PR subscription card failed {repo_key}/{_num}: {_e}")
        return None


# Issue #6905：issue 状态迁移矩阵（来源态 → 合法目标态，唯一事实源）。
# awaiting-input 与 reactivate 的合法来源态都由本矩阵反向派生，PUT /status 也按本矩阵校验。
# - awaiting_input：澄清属用户决策，pending_review（阶段审核点）也可回落到等用户；
# - processing：reactivate 把中转/失败态拉回可处理态，active 已在处理中不重复迁移。
_TASK_STATUS_FLOWS = {
    "active": ("processing", "awaiting_input", "pending_review", "cancelled", FAILED_ISSUE_STATUS),
    "processing": ("awaiting_input", "pending_review", "completed", "cancelled", "active", FAILED_ISSUE_STATUS),
    "awaiting_input": ("processing", "pending_review", "cancelled"),
    "pending_review": ("processing", "awaiting_input", "completed", "cancelled"),
    "completed": ("pending_review",),
    "cancelled": ("active",),
    # failed 为可恢复终态：可回到 processing（重派/恢复）、cancelled（人工取消）
    # 或 pending_review（迟到审核点结算）；禁止直接 completed。
    FAILED_ISSUE_STATUS: ("processing", "cancelled", "pending_review"),
}


def issue_transition_sources(target_status: str) -> tuple:
    """返回迁入 ``target_status`` 的合法来源态（迁移矩阵反向查询，未知目标态返回空元组）。"""
    _t = str(target_status or "").strip()
    return tuple(s for s, targets in _TASK_STATUS_FLOWS.items() if _t in targets)


def issue_transition_targets(source_status: str) -> tuple:
    """返回从 ``source_status`` 可合法迁入的目标态（迁移矩阵正向查询）。"""
    return _TASK_STATUS_FLOWS.get(str(source_status or "").strip(), ())


_AWAITING_INPUT_SOURCE_STATUSES = issue_transition_sources("awaiting_input")
# reactivate 只承接真正需要回迁的态；active/processing 已在可处理态，按幂等处理。
_REACTIVATABLE_STATUSES = issue_transition_sources("processing")
_REACTIVATE_IDEMPOTENT_STATUSES = ("active", "processing")


def declare_issue_awaiting_input(repo_key: str, issue_number: int,
                                 questions: object = "", notify: bool = True,
                                 issue_id: int = 0) -> dict:
    """把需要用户判断的等待显式落到既有 ``awaiting_input`` 状态（唯一实现）。

    「提问即进入等待确认」的服务端落点，与 ``POST /api/issues/{id}/awaiting-input``
    **共用同一实现**（Issue #5454 复审 Standards 1/5）：只做矩阵合法来源态
    （active/processing/pending_review，Issue #6905）→ awaiting_input 的幂等条件
    更新，不新增状态枚举；真实变更时补齐 ``conversation_id``
    并复用既有实现 ``maybe_notify_review_point_status`` → ``_run_awaiting_notify``
    卡片/会话通知，等待期不推进、不自行收尾。

    返回 ``{"changed": bool, "status": str, "current_status": str, "reason": str}``；
    任何异常都不上抛，调用方据此决定是否继续（失败时 changed=False，仍需按原失败语义收口）。
    ``reason`` 是机器可读的状态分支（调用方据此区分幂等成功与不可迁移失败）：

    - ``""``：真实迁移到 awaiting_input；
    - ``already_awaiting_input``：已处于 awaiting_input，幂等无需变更；
    - ``terminal_status``：completed/cancelled，已收敛单据不可再迁移；
    - ``not_transitionable``：不在合法来源态的其它态（如 failed），需先重新激活任务；
    - ``missing_repo_or_issue`` / ``missing_questions`` / ``issue_not_found`` / ``error``：
      参数或数据缺失（不改状态，不发通知）。
    """
    num = int(issue_number or 0)
    if not repo_key or not num:
        return {"changed": False, "status": "", "current_status": "",
                "reason": "missing_repo_or_issue"}
    try:
        text = normalize_awaiting_questions(questions)
    except ValueError:
        text = ""
    if not text:
        return {"changed": False, "status": "", "current_status": "",
                "reason": "missing_questions"}
    try:
        with db_lock:
            c = _rt_db.cursor()
            if int(issue_id or 0) > 0:
                c.execute("SELECT id, user_id, title, status FROM issue WHERE id=?",
                          (int(issue_id),))
            else:
                c.execute("SELECT id, user_id, title, status FROM issue "
                          "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                          (repo_key, num))
            row = c.fetchone()
            if not row:
                return {"changed": False, "status": "", "current_status": "",
                        "reason": "issue_not_found"}
            issue_id, user_id, title, cur_status = row[0], row[1] or 0, row[2] or "", row[3] or ""
            if cur_status in _ISSUE_TERMINAL_STATUSES:
                return {"changed": False, "status": cur_status,
                        "current_status": cur_status, "reason": "terminal_status"}
            if cur_status == "awaiting_input":
                return {"changed": False, "status": cur_status,
                        "current_status": cur_status, "reason": "already_awaiting_input"}
            if cur_status not in _AWAITING_INPUT_SOURCE_STATUSES:
                return {"changed": False, "status": cur_status,
                        "current_status": cur_status, "reason": "not_transitionable"}
            placeholders = ",".join("?" for _ in _AWAITING_INPUT_SOURCE_STATUSES)
            c.execute(
                f"UPDATE issue SET status='awaiting_input' WHERE id=? "
                f"AND status IN ({placeholders})",
                (issue_id,) + _AWAITING_INPUT_SOURCE_STATUSES)
            changed = c.rowcount > 0
            _rt_db.commit()
            c.execute("SELECT status FROM issue WHERE id=?", (issue_id,))
            _row = c.fetchone()
            status = (_row[0] or "") if _row else ""

        conv_id = ""
        if changed and str(user_id or "") not in ("", "0"):
            # 复用既有通路：补齐任务会话 id（等待期「去对话」可回链该需求）。
            try:
                conv_id = _ensure_task_conversation(user_id, repo_key, num, title, "",
                                                    write_context_on_reuse=False)
                if conv_id:
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("UPDATE issue SET conversation_id=? WHERE id=?",
                                  (conv_id, issue_id))
                        _rt_db.commit()
            except Exception as e:
                log.warning(f"Issue awaiting-input: conversation ensure failed: {e}")

        if changed:
            log.info(f"Issue awaiting-input declared: {repo_key}/#{num} -> awaiting_input "
                     f"issue={issue_id} (questions={text[:60]})")
            if notify:
                maybe_notify_review_point_status(repo_key, num, "awaiting_input", text)
            return {"changed": True, "status": status or "awaiting_input",
                    "current_status": status or "awaiting_input", "reason": ""}
        # 条件更新未命中：读回真值区分「并发已入等待态」与「其余不可迁移态」。
        if status == "awaiting_input":
            reason = "already_awaiting_input"
        elif status in _ISSUE_TERMINAL_STATUSES:
            reason = "terminal_status"
        else:
            reason = "not_transitionable"
        return {"changed": False, "status": status, "current_status": status,
                "reason": reason}
    except Exception as e:
        log.warning(f"Issue awaiting-input declare failed {repo_key}/#{num}: {e}")
        return {"changed": False, "status": "", "current_status": "", "reason": "error"}


def reactivate_issue(repo_key: str, issue_number, operator_id=0,
                     operator: str = "") -> dict:
    """中转/失败态回迁可处理态 ``processing``（幂等，复用既有单一迁移实现）。

    合法来源态取迁移矩阵 ``issue_transition_sources("processing")``：awaiting_input /
    pending_review 复用 ``_resume_issue_waiting``（含 pending_review 的 stage 回落），
    failed 复用 ``resume_issue_from_failed``；两者最终都落到 ``_resume_issue_rows``
    的条件更新，不另写一份迁移 SQL。completed/cancelled 等终态拒绝且不写状态。

    返回 ``{"changed", "status", "reason"}``：
    ``""`` 真实迁移、``already_active``（active/processing 幂等）、``terminal_status``、
    ``terminal_delivery_suppressed``（交付终态 PR merged + Issue closed 抑制回迁）、
    ``not_transitionable``、``issue_not_found``、``missing_repo_or_issue``、``error``。
    """
    num = native_issue_number(issue_number)
    if not repo_key or num in ("", None):
        return {"changed": False, "status": "", "reason": "missing_repo_or_issue"}
    cur = _read_issue_status(repo_key, num)
    if not cur:
        return {"changed": False, "status": "", "reason": "issue_not_found"}
    if cur in _ISSUE_TERMINAL_STATUSES:
        return {"changed": False, "status": cur, "reason": "terminal_status"}
    if cur in _REACTIVATE_IDEMPOTENT_STATUSES:
        return {"changed": False, "status": cur, "reason": "already_active"}
    if cur not in _REACTIVATABLE_STATUSES:
        return {"changed": False, "status": cur, "reason": "not_transitionable"}
    try:
        if cur == FAILED_ISSUE_STATUS:
            changed = resume_issue_from_failed(repo_key, num)
        else:
            changed = _resume_issue_waiting(repo_key, num)
    except Exception as e:  # noqa: BLE001 - 与其它迁移入口一致不上抛
        log.warning(f"Issue reactivate failed {repo_key}/#{num}: {e}")
        return {"changed": False, "status": cur, "reason": "error"}
    status = _read_issue_status(repo_key, num) or cur
    if changed:
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_reactivated", operator_id=operator_id or 0,
                      detail={"repo_key": repo_key,
                              "issue_number": str(num),
                              "from_status": cur,
                              "to_status": status,
                              "operator": operator or ""})
        except Exception as e:  # noqa: BLE001 - 审计失败不阻断已落地的迁移
            log.warning(f"Issue reactivate audit failed {repo_key}/#{num}: {e}")
        log.info(f"Issue reactivated: {repo_key}/#{num} {cur} -> processing "
                 f"(operator={operator or '-'})")
        return {"changed": True, "status": status, "reason": ""}
    # 未翻转：交付终态抑制（PR merged + Issue closed）或并发改写。
    # ``_resume_issue_waiting`` 在交付终态时直接短路（状态仍是 awaiting_input/
    # pending_review），必须与「来源态本就不支持」区分，否则 409 会把抑制误报为
    # not_transitionable，给出自指的回迁指引。
    if status in _ISSUE_TERMINAL_STATUSES:
        reason = "terminal_status"
    elif status in _REACTIVATE_IDEMPOTENT_STATUSES:
        reason = "already_active"
    elif is_issue_delivery_terminal(repo_key, num):
        reason = TERMINAL_DELIVERY_SUPPRESS_REASON
    else:
        reason = "not_transitionable"
    return {"changed": False, "status": status, "reason": reason}

# Issue #2381：末节点判据统一口径——`next=="done"` 与空串（无下游）均视为末节点。
# 此前 _is_last_stage_node 仅认 "done"、_pipeline_last_node_check 同时认 ""，CLI 流水线
# 末节点 next 为空串时 review-pass 的末节点放宽失效，target=done 恒 noop:not_pending_review。
_LAST_NODE_NEXT_VALUES = ("done", "")

def _next_is_last_node(next_value) -> bool:
    """统一末节点判据：next 为 'done' 或空串（无下游节点）时为真。

    Issue #2381 review: only string values may be interpreted. A missing key
    (None) still means "no downstream node", but any other type (0, False,
    numbers) is a configuration error and must NOT be treated as the last
    node -- the previous `str(value or "")` turned 0 into "" and failed open.
    """
    if next_value is None:
        return True
    if not isinstance(next_value, str):
        return False
    return next_value.strip() in _LAST_NODE_NEXT_VALUES


# ===== Issue #2251: 组织下派聚合收口（组织 Issue 评论 + 状态归一）=====
_ORG_AGG_TERMINAL_TARGETS = ("completed", "needs_review", "failed", "cancelled")
_ORG_AGG_STATUS_LABEL = {
    "completed": "已完成",
    "needs_review": "待人工审核",
    "partial_failed": "部分失败",
    "failed": "失败",
    "cancelled": "已取消",
}
_ORG_AGG_TARGET_LABEL = {
    "completed": "completed",
    "needs_review": "needs_review",
    "failed": "failed",
    "cancelled": "cancelled",
}


def _org_repo_bot_token(repo_key: str) -> str:
    """按仓库取组织仓库 bot token（平台卡/通用凭据链，不写 GitHub/GitCode 二元分支）。"""
    try:
        from src.domains.mgmt import public as _mgmt_token
        return _mgmt_token.repo_bot_token(repo_key=repo_key) or ""
    except Exception as _e:
        log.warning(f"org-aggregate: load bot token failed repo={repo_key}: {_e}")
        return ""


def _org_pr_link(repo_key: str, pr_number: int) -> str:
    if not pr_number:
        return ""
    try:
        from src.domains.mgmt import public as _mgmt_public
        url = _mgmt_public.repo_pr_url(repo_key, int(pr_number))
        return f"[#{int(pr_number)}]({url})" if url else f"#{int(pr_number)}"
    except Exception:
        return f"#{int(pr_number)}"


def build_org_issue_aggregate_comment(dispatch: dict, targets: list[dict],
                                     terminal_status: str) -> str:
    """组织 Issue 聚合评论正文：结论 + 每个 target 的子 Issue/任务/PR + 待审/失败清单。"""

    counts: dict[str, int] = {}
    for t in targets:
        st = str(t.get("status") or "")
        counts[st] = counts.get(st, 0) + 1
    label = _ORG_AGG_STATUS_LABEL.get(terminal_status, terminal_status)
    stats = " / ".join(f"{k} {v}" for k, v in sorted(counts.items())) if counts else "无"
    lines = [
        f"## 组织需求聚合结论：{label}",
        "",
        f"- 批次：dispatch #{dispatch.get('id') or ''}",
        f"- 收口版本：v{int(dispatch.get('revision') or 1)}",
        f"- 批次状态：**{terminal_status}**",
        f"- 目标统计：{stats}",
        "",
        "| 目标仓库 | 状态 | 子 Issue | 任务 | PR | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    pending_review: list[str] = []
    failed: list[str] = []
    for t in targets:
        repo_key = str(t.get("repo_key") or "")
        st = str(t.get("status") or "")
        child = native_issue_number(t.get("child_issue_number") or "")
        task_id = int(t.get("child_task_id") or 0)
        child_cell = (f"[#{child}]({_vcs_issue_url(repo_key, child)})"
                      if is_actionable_issue_number(child) else "-")
        pr_cell = _org_pr_link(repo_key, int(t.get("pr_number") or 0)) or "-"
        note = str(t.get("error") or "").replace("|", "\\|")[:200] or "-"
        lines.append(
            f"| {repo_key} | {_ORG_AGG_TARGET_LABEL.get(st, st or '-')} | {child_cell} | "
            f"{task_id or '-'} | {pr_cell} | {note} |")
        if st == "needs_review":
            pending_review.append(f"- {repo_key}（子 Issue {child_cell}）：待人工审核")
        elif st == "failed":
            failed.append(f"- {repo_key}（子 Issue {child_cell}）：{note}")
    if pending_review:
        lines.extend(["", "### 待审目标", *pending_review])
    if failed:
        lines.extend(["", "### 失败目标", *failed])
    if not targets:
        lines.append("")
        lines.append("无目标。")
    if any(bool(t.get("sre_skipped")) for t in targets if isinstance(t, dict)):
        lines.extend([
            "",
            "_部署说明：组织下派默认跳过目标仓库末尾的 SRE/部署节点；"
            "部署由组织级后续流程负责，目标仓库无需自行部署。_",
        ])
    lines.extend([
        "",
        "聚合由服务端组织流水线自动生成；仅当全部目标进入终态时才会收口。",
    ])
    return "\n".join(lines)


def finalize_org_issue_aggregation(dispatch: dict, targets: list[dict],
                                   terminal_status: str, *,
                                   auto_finalize: bool = False) -> dict:
    """Issue #2251：组织 Issue 幂等收口（聚合评论 + 最终状态归一）。

    - 未全部终态 → ``{"action": "pending", "remaining": [...]}``，不写评论、不改状态
      （禁止提前 pending_review）；
    - 全部 cancelled / 批次 cancelled → 组织 Issue `cancelled`；
    - auto_finalize 且全部 completed → `completed` + stage=done；
    - 其余终态 → `pending_review`（needs_review / failed 原因已在评论列明）；
    - 评论 best-effort（无 token / VCS 失败不阻断状态归一），调用方负责幂等触发。
    """
    org_repo_key = str(dispatch.get("org_repo_key") or "")
    # D105/A12：org_issue_number 已放宽为平台原生 ident（数字或 Gitee IK* 字符串），
    # dispatch.id 已改为 TEXT uuid 主键——两者都不能再 int() 强转（uuid 会直接
    # ValueError，整条下派收口链路 500）。
    issue_number = native_issue_number(dispatch.get("org_issue_number") or "")
    dispatch_id = str(dispatch.get("id") or "")
    revision = int(dispatch.get("revision") or 1)
    if not org_repo_key or not is_actionable_issue_number(issue_number):
        return {"action": "skipped", "reason": "no_org_issue"}

    remaining = [
        {"repo_key": t.get("repo_key") or "", "status": t.get("status") or ""}
        for t in targets
        if str(t.get("status") or "") not in _ORG_AGG_TERMINAL_TARGETS
    ]
    if remaining:
        return {"action": "pending", "remaining": remaining,
                "dispatch_id": dispatch_id, "issue_status": ""}

    statuses = [str(t.get("status") or "") for t in targets]
    comment_posted = False
    comment_error = ""
    body = build_org_issue_aggregate_comment(dispatch, targets, terminal_status)
    _already_posted = False
    if dispatch_id:
        try:
            from src.domains.mgmt import public as _mgmt_public

            _already_posted = bool(
                _mgmt_public.get_dispatch_aggregate_comment(
                    dispatch_id, terminal_status, revision))
        except Exception as _e:
            log.warning(f"org-aggregate: read comment flag failed dispatch={dispatch_id}: {_e}")
    token = _org_repo_bot_token(org_repo_key)
    if token and not _already_posted:
        try:
            from src.domains.runtime.vcs.api_client import VcsApiClient
            from src.kernel.repo_key import parse_repo_key
            provider, owner, name = parse_repo_key(org_repo_key)
            # post_issue_comment 的网络/上游失败以 {"error": ...} 返回（不抛异常）；
            # 必须显式判错，否则会把「评论未发出」记成已发并落 comment_posted=1。
            _resp = VcsApiClient(provider, token, owner, name).post_issue_comment(issue_number, body)
            if isinstance(_resp, dict) and _resp.get("error"):
                raise RuntimeError(str(_resp.get("error"))[:300])
            comment_posted = True
            log.info(f"org-aggregate: comment posted repo={org_repo_key} "
                     f"issue=#{issue_number} dispatch={dispatch_id} status={terminal_status}")
        except Exception as _e:
            log.warning(f"org-aggregate: comment post failed repo={org_repo_key} "
                        f"issue=#{issue_number}: {_e}")
            comment_error = f"comment: {_e}"[:500]
    elif _already_posted:
        log.info(f"org-aggregate: comment already posted, skip dispatch={dispatch_id} "
                 f"status={terminal_status}")
    else:
        log.info(f"org-aggregate: skip comment (no bot token) repo={org_repo_key} "
                 f"issue=#{issue_number}")
    if dispatch_id and comment_posted:
        try:
            from src.domains.mgmt import public as _mgmt_public

            _mgmt_public.mark_dispatch_aggregate_comment(
                dispatch_id, terminal_status, revision)
        except Exception as _e:
            log.warning(f"org-aggregate: persist comment flag failed dispatch={dispatch_id}: {_e}")

    all_completed = bool(statuses) and all(s == "completed" for s in statuses)
    all_cancelled = bool(statuses) and all(s == "cancelled" for s in statuses)
    if terminal_status == "cancelled" or all_cancelled:
        target_status, reason = "cancelled", "org_dispatch_cancelled"
    elif auto_finalize and all_completed:
        target_status, reason = "completed", _AUTO_FINALIZED_REASON
    else:
        target_status, reason = "pending_review", ""

    with db_lock:
        c = _rt_db.cursor()
        if reason:
            c.execute(
                "UPDATE issue SET status=?, completed_reason=?, completed_at=datetime('now') "
                "WHERE repo_key=? AND issue_number=? AND status IN "
                f"({_PROGRESS_SOURCE_SQL})",
                (target_status, reason, org_repo_key, issue_number),
            )
        else:
            c.execute(
                "UPDATE issue SET status=?, completed_reason=NULL, completed_at=NULL "
                "WHERE repo_key=? AND issue_number=? AND status IN "
                f"({_PROGRESS_SOURCE_SQL})",
                (target_status, org_repo_key, issue_number),
            )
        _rt_db.commit()
        _changed = c.rowcount > 0
        c.execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (org_repo_key, issue_number),
        )
        _row = c.fetchone()
    actual_status = (_row[0] if _row else "") or target_status
    if target_status == "completed" or target_status == "cancelled":
        try:
            from src.api.session_store import set_issue_stage
            set_issue_stage(org_repo_key, f"#{issue_number}",
                            "done" if target_status == "completed" else target_status,
                            "org_aggregate")
        except Exception as _se:
            log.warning(f"org-aggregate: set stage failed repo={org_repo_key} "
                        f"issue=#{issue_number}: {_se}")
    log.info(f"org-aggregate: finalized dispatch={dispatch_id} status={terminal_status} "
             f"org_issue=#{issue_number} issue_status={actual_status} changed={_changed} "
             f"comment={comment_posted}")
    return {
        "action": "finalized",
        "dispatch_id": dispatch_id,
        "revision": revision,
        "terminal_status": terminal_status,
        "issue_status": actual_status,
        "changed": bool(_changed),
        "comment_posted": comment_posted,
        "comment_error": comment_error,
        "remaining": [],
    }


def _is_last_stage_node(repo_key: str, issue_number: int) -> bool:
    """当前 issue.stage 是否为流水线末节点（next=='done' 或无下游节点）。

    与 `_pipeline_last_node_check` 共用 `_next_is_last_node` 判据（Issue #2381 统一口径）；
    stage 不可推定 / 未知 / 已终态 → 保守返回 False（review-pass 归一兜底用）。
    """
    try:
        from src.api.session_store import get_issue_stage, get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config  # 跨域走 owner public
        _issue_id = f"#{issue_number}"
        _st = get_issue_stage(repo_key, _issue_id) or {}
        _cur = (_st.get("stage") or "").strip()
        if not _cur or _cur in ("done", "pending_review"):
            return False
        _scene = get_issue_scene(repo_key, _issue_id)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _cfg = get_pipeline_config(_scene_id, repo_key=repo_key) or {}
        from src.domains.runtime.engine.engine_select import node_matches_agent_role
        # stage 是角色（tag），组织场景节点 id 与 tag 不同 → 必须按角色匹配。
        for _n in (_cfg.get("nodes") or []):
            if node_matches_agent_role(_n, _cur):
                return _next_is_last_node(_n.get("next"))
        return False
    except Exception:
        return False

# Issue #1599：审核动作未命中原因分类所依赖的终态集合
_ISSUE_TERMINAL_STATUSES = ("completed", "cancelled")

def issue_status_text(raw) -> str:
    """issue.status 列的统一出口归一（Issue #4022 QA Standards-2/-4：共用 accessor）。

    status 列可空（schema DDL `TEXT DEFAULT 'active'` 不排除 NULL）：None/空 → ""，
    统一 strip，避免「缓存 None vs 回读 ""」恒不等的口径分裂。所有读侧
    （`issues status get` / `_read_issue_status` / `_read_issue_status_by_id` /
    列表缓存核对）共用本函数，保证同一行读数恒同值。
    """
    return ((raw if raw is not None else "") or "").strip()


def _read_issue_status(repo_key: str, issue_number: int, c=None) -> str:
    """回读 issue 表真实 status（空串 = 无行或回读失败，由调用方兜底）。

    传入 ``c`` 时复用调用方游标（调用方须已持 ``db_lock``），用于同一事务内的读取/写后复读；
    不传则自取锁与游标。
    """
    try:
        if c is not None:
            _r = _issue_repo.select_issue_status(c, repo_key, issue_number)
            return issue_status_text(_r[0] if _r else "")
        with db_lock:
            _cur = _rt_db.cursor()
            _r = _issue_repo.select_issue_status(_cur, repo_key, issue_number)
        return issue_status_text(_r[0] if _r else "")
    except Exception as _e:
        log.warning(f"read issue status failed {repo_key}/#{issue_number}: {_e}")
        return ""

def read_issue_row_by_id(issue_id) -> tuple:
    """按内部主键回读需求权威行，返回 `(found, stage, status)`（单次查询）。

    Issue #4022：`issues detail` 顶层、内嵌 pipeline、独立 `/pipeline` 与
    `issues status get` 全部从同一权威行（内部主键）派生，镜像 repo_key 下同号
    多行时不会出现同一 Issue 读数相反。

    `found=False`（无行/回读异常）时返回 `(False, "", "")`，调用方可回退聚合兜底；
    `found=True` 且 status 为空串表示「权威行存在但 status 为空」，调用方必须覆盖
    为空，不得透出镜像行值。status 经 `issue_status_text` 统一归一（None → ""，
    统一 strip），与列表/status get 出口同口径。
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            _r = _issue_repo.select_issue_stage_status_by_id(c, issue_id)
        if not _r:
            return (False, "", "")
        return (True, (_r[0] or ""), issue_status_text(_r[1]))
    except Exception as _e:
        log.warning(f"read issue row by id failed #{issue_id}: {_e}")
        return (False, "", "")


def _read_issue_status_by_id(issue_id):
    """按内部主键回读 issue.status；无行或回读失败 → None（调用方保留兜底值）。

    与 `read_issue_row_by_id` 共用同一查询/归一逻辑，仅把「行不存在/读失败」

    折叠为 None，便于 detail 顶层区分「可回退兜底」与「权威值为空串」。
    """
    _found, _stage, _status = read_issue_row_by_id(issue_id)
    return _status if _found else None



def read_issue_business_status_by_id(issue_id) -> tuple:
    """按内部主键回读 `(found, stage, status)`；兼容别名，等同 `read_issue_row_by_id`。"""
    return read_issue_row_by_id(issue_id)


def _has_other_active_nodes(cursor, repo_key: str, num, event_seq: int = 0) -> bool:
    """除本次失败事件自身外，是否仍有 ACTIVE_TASK_STATUSES 节点在跑。"""
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    _ph = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    cursor.execute(
        "SELECT 1 FROM agent_tasks WHERE repo_key=? "
        "AND (issue_id=? OR issue_id=?) AND status IN (" + _ph + ") "
        "AND (event_seq IS NULL OR event_seq<>?) LIMIT 1",
        (repo_key, f"#{num}", str(num), *ACTIVE_TASK_STATUSES, int(event_seq or 0)))
    return cursor.fetchone() is not None


def mark_issue_failed_with_cursor(cursor, repo_key: str, issue_ref,
                                  event_seq: int = 0) -> bool:
    """Issue #4238：cursor/事务内版失败回写（不加锁、不提交，由调用方持有事务）。

    与 :func:`mark_issue_failed_if_no_active_nodes` 同口径，供已持 ``db_lock`` 或
    sweeper 专用连接游标的终态收敛路径复用（级联/孤儿/引擎离线 sweeper），避免在
    临界区内嵌套获取不可重入的 ``db_lock``。

    口径（Spec v2）：
    - 仅当该 issue 当前 status ∈ {active, processing} 时允许迁移，避免覆盖
      completed/cancelled（并发完成的单据不得被迟到的失败信号拉回）；
    - 判定依据为 ``agent_tasks`` 是否仍有 ACTIVE_TASK_STATUSES 节点；调用方传入
      本次失败事件 ``event_seq``，其自身任务行不计入「其它在跑节点」；
    - 任一条件不满足即不动状态（多节点中途失败仍保持 processing）。
    """
    from src.api.pipeline_constants import FAILED_ISSUE_STATUS
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        return False
    if _has_other_active_nodes(cursor, repo_key, num, event_seq):
        return False
    cursor.execute(
        "UPDATE issue SET status=?, completed_reason=NULL, completed_at=NULL "
        "WHERE repo_key=? AND issue_number=? AND status IN ('active','processing')",
        (FAILED_ISSUE_STATUS, repo_key, num))
    return bool(getattr(cursor, "rowcount", 0) or 0)


def mark_issue_failed_if_no_active_nodes(repo_key: str, issue_ref, event_seq: int = 0) -> bool:
    """Issue #4238：节点失败时在「无其它在跑节点」前提下把需求置为 failed（加锁提交版）。

    供事件终态钩子（``_fail_event`` / ``update_event_status`` / ``update_event_complete``）
    调用；已持有事务的路径改用 :func:`mark_issue_failed_with_cursor`。

    Issue #6587：即时失败路径同样先过未消费产物守卫——无其它在跑节点但仍有未复审
    新 head / 待处理审核时挂起为等待态并留回执，不置 failed（#1090 被 sandbox_evict
    杀掉的 QA 场景）。守卫只在「无其它在跑节点」后执行，避免在途 QA 重试被误挂起。
    """
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            _has_active = _has_other_active_nodes(c, repo_key, num, event_seq)
        if not _has_active and _issue_has_unconsumed_artifacts(repo_key, num):
            _suspend_issue_for_unconsumed(repo_key, num)
            return False
        with db_lock:
            c = _rt_db.cursor()
            changed = mark_issue_failed_with_cursor(c, repo_key, num, event_seq)
            _rt_db.commit()
        if changed:
            log.info(f"Issue #{num} -> failed (no other active nodes, seq={event_seq})")
        return changed
    except Exception as _e:
        log.warning(f"mark issue failed failed {repo_key}/#{num} seq={event_seq}: {_e}")
        return False


def issue_is_failed_without_active_nodes(repo_key: str, issue_ref) -> bool:
    """Issue #5304：需求是否已处于 ``failed`` 且无在跑节点（可挂重试/告警的恢复态）。

    派发失败主路径里 ``_fail_event`` 会**先**把 ``issue.status`` 置 ``failed``，
    随后恢复入口 ``handle_qa_dispatch_failure`` 再调 ``mark_issue_failed_if_no_active_nodes``
    时，条件 UPDATE（仅命中 active/processing）返回 False，导致重试链与可见告警被
    状态预置抵消。本函数沿用"无其它在跑节点"同一判定，把"已因本次失败置 failed"
    视为可恢复：只要当前状态就是 failed 且无在跑任务，就允许挂链+告警。
    """
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                      (repo_key, num))
            row = c.fetchone()
            if not row or str(row[0] or "") != FAILED_ISSUE_STATUS:
                return False
            if _issue_has_active_tasks(c, repo_key, num):
                return False
        return True
    except Exception as _e:
        log.warning(f"issue failed-without-active check failed {repo_key}/#{num}: {_e}")
        return False


def resume_issue_from_failed(repo_key: str, issue_ref) -> bool:
    """Issue #4238：失败事件重派成功后把需求从 failed 恢复为 processing。

    幂等：仅 failed 命中，其它状态（含并发完成的 completed/cancelled）一律不动。
    交付终态（PR merged + Issue closed）不恢复：与 ``_resume_issue_waiting`` 共用
    ``is_issue_delivery_terminal`` 单点判定，否则 failed + 已交付会绕过终态抑制重新
    进入 processing（Issue #4170 承诺的 delivery-terminal refused）。
    """
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        return False
    if is_issue_delivery_terminal(repo_key, num):
        log.info(f"Issue #{num} resume from failed suppressed: {repo_key} "
                 f"delivery terminal (PR merged + issue closed)")
        return False
    try:
        changed, _stage, _owner = _resume_issue_rows(repo_key, num, ("failed",))
        if changed:
            log.info(f"Issue #{num} resumed from failed -> processing")
        return changed
    except Exception as _e:
        log.warning(f"resume issue from failed failed {repo_key}/#{num}: {_e}")
        return False


def resume_issue_from_failed_on_latest_event(repo_key: str, issue_ref, event_seq: int,
                                             agent_type: str = "") -> bool:
    """把 failed 的需求恢复为 processing：只认失败节点自己的重试完成。

    判据与状态翻转压在同一条条件 UPDATE 内，读判据与写不跨锁：有更新的流水线
    事件在此期间落地时，该 UPDATE 不命中，恢复不会把最新状态吞掉。

    留痕事件（``SYSTEM_TRACE_EVENT_TYPES``）不是执行载体，不参与判据——它们恰好
    落在失败与重试完成之间，计入判据会让恢复永不发生。

    节点维度：本次事件必须是该 Issue 的最新流水线事件，且同一 ``agent_type``
    的上一条流水线事件是 failed。另一个节点的完成不代表本节点已恢复；只有
    「失败后由本节点自己重试完成」才翻转。
    """
    from src.kernel.issue_ident import card_ident_number
    from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
    num = card_ident_number(issue_ref)
    if not num:
        return False
    _tr_ph = ",".join("?" * len(SYSTEM_TRACE_EVENT_TYPES))
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                "WHERE repo_key=? AND issue_number=? AND status='failed' "
                "AND ? = (SELECT MAX(seq) FROM events WHERE repo_key=? "
                "AND (issue_id=? OR issue_id=?) "
                f"AND event_type NOT IN ({_tr_ph})) "
                "AND 'failed' = (SELECT status FROM events WHERE repo_key=? "
                "AND (issue_id=? OR issue_id=?) AND agent_type=? "
                f"AND event_type NOT IN ({_tr_ph}) AND seq < ? "
                "ORDER BY seq DESC LIMIT 1)",
                (repo_key, num, int(event_seq or 0), repo_key, f"#{num}", str(num))
                + SYSTEM_TRACE_EVENT_TYPES
                + (repo_key, f"#{num}", str(num), agent_type)
                + SYSTEM_TRACE_EVENT_TYPES + (int(event_seq or 0),))
            changed = c.rowcount > 0
            _rt_db.commit()
        if changed:
            log.info(f"Issue #{num} resumed from failed on latest event seq={event_seq}")
        return changed
    except Exception as _e:
        log.warning(f"resume issue from failed on latest event failed "
                    f"{repo_key}/#{num} seq={event_seq}: {_e}")
        return False


# Issue #5087：失败终态派生/存量回填——列表与详情同源（均落 issue.status）。
# 只从非终态来源派生 failed，避免覆盖 completed/cancelled/pending_review/awaiting_input。
# 与 _PROGRESS_SOURCE_SQL 同源取「常规运行态」子集，避免字面量在多处散落漂移。
_FAILED_RECONCILE_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES if s in ("active", "processing"))
_FAILED_RECONCILE_SOURCE_SQL = ",".join(
    f"'{s}'" for s in _FAILED_RECONCILE_SOURCE_STATUSES)
# 不回写失败信号的事件类型（审计/指派元数据，不代表流水线推进或恢复）。
# 系统留痕（重派/停滞/阻塞/处置）也不是执行载体：失败/挂起回执是
# ``runtime_blocked`` 系统留痕，若计入最新流水线信号会顶替真实 failed，
# 阻断失败回填（Issue #6587 S1）。
_PIPELINE_SIGNAL_IGNORED_EVENT_TYPES = (
    "admin_action", "assignee_changed", *SYSTEM_TRACE_EVENT_TYPES)
# 失败事件落库后需静置该时长才允许回填：避免与新派发/评论触发的在途流水线竞态
# （#4238 的失败回写已覆盖即时失败；此处只兜底存量/遗漏，宁晚勿错）。
# B2 数值五源（2026-11-30 平台复审，MR !2638）：
# <undecided: 需要失败事件→新派发/评论触发的在途窗口分布（p50/p99）实测；
# 10 分钟为「远大于常见评论间隔」的 policy bound，env 可测量后调整>。
_FAILED_RECONCILE_GRACE_SECONDS = int(
    (os.environ.get("GRAPE_FAILED_RECONCILE_GRACE_SECONDS") or "600").strip() or 600)


def _issue_ident_variants(issue_number) -> tuple:
    """issue 表编号 → events/agent_tasks.issue_id 的候选写法（``#N`` 与 ``N``）。"""
    from src.kernel.issue_ident import normalize_issue_ident
    _s = str(issue_number if issue_number is not None else "").strip().lstrip("#")
    if not _s:
        return ()
    _s = normalize_issue_ident(_s)
    return tuple(dict.fromkeys([f"#{_s}", _s]))


@contextlib.contextmanager
def _reconcile_cursor(cursor=None):
    """复用外部 sweeper 游标（``_sweep_cursor``）；未传入时回落主库 + ``db_lock``。"""
    if cursor is not None:
        yield cursor
        return
    with db_lock:
        yield _rt_db.cursor()


def _batch_issues_with_active_tasks(repo_issue_keys, cursor=None) -> set:
    """返回仍存在 ``ACTIVE_TASK_STATUSES`` 节点的 ``(repo_key, '#num')`` 集合（Issue #5087）。

    与失败回写（``mark_issue_failed_with_cursor``）同口径：只要有 queued/dispatched/
    running/pending_self_report 节点就视为「流水线仍在推进」，不派生 failed。
    """
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    out: set = set()
    if not repo_issue_keys:
        return out
    _by_repo: dict = {}
    for _rk, _num in repo_issue_keys:
        _by_repo.setdefault(_rk, set()).update(_issue_ident_variants(_num))
    _ph = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    try:
        with _reconcile_cursor(cursor) as c:
            for _rk, _variants in _by_repo.items():
                if not _variants:
                    continue
                _ip = ",".join("?" for _ in _variants)
                c.execute(
                    f"SELECT DISTINCT issue_id FROM agent_tasks WHERE repo_key=? "
                    f"AND issue_id IN ({_ip}) AND status IN ({_ph})",
                    [_rk, *_variants, *ACTIVE_TASK_STATUSES])
                for row in c.fetchall():
                    _n = str(row[0] or "").strip().lstrip("#")
                    if _n:
                        out.add((_rk, f"#{_n}"))
    except Exception as e:  # noqa: BLE001 - 扫描失败不阻断调用方
        log.warning(f"failed-status reconcile: active-task scan failed: {e}")
    return out


def _batch_latest_pipeline_event_status(repo_issue_keys, cursor=None) -> dict:
    """返回 ``{(repo_key, '#num'): (最新流水线事件 status, completed_at)}``（Issue #5087）。

    只统计流水线信号事件（``event_type`` 不在
    ``_PIPELINE_SIGNAL_IGNORED_EVENT_TYPES``，且为 agent 执行事件或 ``issue_comment``），
    跳过 ``skipped``/``deduped`` 留痕。实体维度按 ``entity_type='issue'`` 过滤（Issue
    #3375 口径）：PR 事件（``entity_type='pull_request'``，issue_id 指向关联需求）不得
    污染需求最新流水线态。每个 issue 只取 ``max(seq)`` 一条——即该需求当前流水线真实
    收尾态。
    """
    from src.domains.runtime.pipeline_status import DEDUP_LEFTOVER_STATUSES
    from src.domains.runtime.event_store import _entity_type_where
    out: dict = {}
    if not repo_issue_keys:
        return out
    _by_repo: dict = {}
    for _rk, _num in repo_issue_keys:
        _by_repo.setdefault(_rk, set()).update(_issue_ident_variants(_num))
    _ignored = _PIPELINE_SIGNAL_IGNORED_EVENT_TYPES
    _ign_ph = ",".join("?" for _ in _ignored)
    _entity_params: list = []
    _entity_where = _entity_type_where("issue", _entity_params)
    try:
        with _reconcile_cursor(cursor) as c:
            for _rk, _variants in _by_repo.items():
                if not _variants:
                    continue
                _ip = ",".join("?" for _ in _variants)
                _where = (
                    f"repo_key=? AND issue_id IN ({_ip}) "
                    f"AND COALESCE(event_type,'') NOT IN ({_ign_ph}) "
                    f"AND (COALESCE(agent_type,'')<>'' OR event_type='issue_comment')"
                    f"{_entity_where}")
                _params = [_rk, *_variants, *_ignored, *_entity_params]
                c.execute(
                    f"SELECT e.issue_id, e.status, e.completed_at FROM events e "
                    f"JOIN (SELECT issue_id, MAX(seq) AS _mseq FROM events "
                    f"WHERE {_where} GROUP BY issue_id) x "
                    f"ON e.issue_id=x.issue_id AND e.seq=x._mseq",
                    _params)
                for _iid, _st, _done in c.fetchall():
                    _n = str(_iid or "").strip().lstrip("#")
                    _st = str(_st or "").strip()
                    if not _n or _st in DEDUP_LEFTOVER_STATUSES:
                        continue
                    out.setdefault((_rk, f"#{_n}"), (_st, str(_done or "")))
    except Exception as e:  # noqa: BLE001 - 扫描失败按「无信号」降级
        log.warning(f"failed-status reconcile: pipeline-event scan failed: {e}")
    return out


def _failed_signal_is_stale(completed_at: str, cutoff) -> bool:
    """失败事件是否已过回填静置窗（无法解析时间按「未过期」保守跳过）。"""
    if not completed_at:
        return False
    try:
        _dt = datetime.fromisoformat(str(completed_at))
    except Exception:  # noqa: BLE001 - 时间格式异常按未过期处理
        return False
    if _dt.tzinfo is None:
        from datetime import timezone as _tz
        _dt = _dt.replace(tzinfo=_tz.utc)
    return _dt <= cutoff


# B2 数值五源（MR !2638 平台复审）：
# <undecided: 需要 events 表行数与批量回填查询 p95 实测定界；200/5000 为
# 「单轮批量上限/扫描上界」policy bound，防单轮拖慢 sweeper>。
_FAILED_RECONCILE_BATCH_LIMIT = 200
_FAILED_RECONCILE_MAX_SCAN = 5000


def _issue_has_unconsumed_artifacts(repo_key: str, issue_number) -> bool:
    """Issue #6587：收割 failed 前校验未消费产物（best-effort，异常按未命中放行）。"""
    try:
        from src.api.watchdog_redispatch_guard import detect_unconsumed_artifacts
        return bool(detect_unconsumed_artifacts(repo_key, issue_number).get("hit"))
    except Exception as e:  # noqa: BLE001 - 守卫失败不阻断既有回填
        log.warning(f"failed-status reconcile: artifact guard skipped {repo_key}/#{issue_number}: {e}")
        return False


def _suspend_issue_for_unconsumed(repo_key: str, issue_number) -> None:
    """Issue #6587：未消费产物兜住 failed 时挂起并留可见回执。"""
    try:
        from src.api.terminal_disposition import suspend_issue_for_unconsumed
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        suspend_issue_for_unconsumed(repo_key, issue_number,
                                     reason="unconsumed_artifacts")
        record_terminal_receipt(repo_key, f"#{issue_number}", "", 0,
                                kind="unconsumed_hold",
                                reason="unconsumed_artifacts")
    except Exception as e:  # noqa: BLE001 - 挂起失败不阻断扫描
        log.warning(f"failed-status reconcile: suspend unconsumed failed "
                    f"{repo_key}/#{issue_number}: {e}")


def reconcile_failed_issue_statuses(limit: int = _FAILED_RECONCILE_BATCH_LIMIT,
                                    max_scan: int = _FAILED_RECONCILE_MAX_SCAN,
                                    cursor=None, repo_key: str = "") -> dict:
    """Issue #5087：回填/存量自愈——失败终态口径成立但 ``issue.status`` 仍未终态的卡片置 failed。

    与 :func:`mark_issue_failed_if_no_active_nodes` 同口径（无 ``ACTIVE_TASK_STATUSES``
    节点）判定，但以「该需求最新流水线事件为 failed」为准而非单次失败事件，覆盖：

    - #4238 上线前已落 failed 事件、但 ``issue.status`` 未回写的历史卡片；
    - 多节点链路全部收敛且无成功收口、但最后一次失败回写被跳过/遗漏的残留。

    只处理 ``status ∈ {active, processing}`` 的行（幂等，不覆盖 completed/cancelled/
    pending_review/awaiting_input）。按内部主键游标分块（单轮最多 ``max_scan`` 条），
    避免全表扫描；返回 ``{"scanned": n, "updated": k}``。

    ``cursor``：事件 sweeper 须传入 ``_sweep_cursor()`` 专用连接，避免批扫描占用进程级
    ``db_lock`` 拖住请求路径（2026-11-15 seq=9762 504 事故）。``repo_key`` 仅用于测试/
    单仓定向扫描，缺省为空表示全库扫描。
    """
    if not limit or int(limit) <= 0:
        return {"scanned": 0, "updated": 0}
    _limit = int(limit)
    _max_scan = max(_limit, int(max_scan or _limit))
    from datetime import timedelta, timezone as _tz
    _cutoff = datetime.now(_tz.utc) - timedelta(seconds=_FAILED_RECONCILE_GRACE_SECONDS)
    _scanned = 0
    _updated = 0
    _last_id = 0
    while _scanned < _max_scan:
        try:
            with _reconcile_cursor(cursor) as c:
                _sql = (
                    f"SELECT id, repo_key, issue_number FROM issue "
                    f"WHERE status IN ({_FAILED_RECONCILE_SOURCE_SQL}) AND id>?")
                _params: list = [_last_id]
                if repo_key:
                    _sql += " AND repo_key=?"
                    _params.append(repo_key)
                _sql += " ORDER BY id ASC LIMIT ?"
                _params.append(_limit)
                c.execute(_sql, _params)
                rows = c.fetchall()
        except Exception as e:  # noqa: BLE001 - 扫描失败返回已得统计
            log.warning(f"failed-status reconcile: candidate scan failed: {e}")
            break
        if not rows:
            break
        _last_id = rows[-1][0]
        _scanned += len(rows)
        _keys = [(r[1], str(r[2])) for r in rows]
        _active = _batch_issues_with_active_tasks(_keys, cursor=cursor)
        _latest = _batch_latest_pipeline_event_status(_keys, cursor=cursor)
        _targets = []
        _held = []
        for _id, _rk, _num in rows:
            _key = (_rk, f"#{str(_num)}")
            if _key in _active:
                continue
            _sig = _latest.get(_key)
            if not _sig or _sig[0] != FAILED_ISSUE_STATUS:
                continue
            if not _failed_signal_is_stale(_sig[1], _cutoff):
                continue
            # Issue #6587：收割置 failed 前校验未消费产物（未复审新 head 等）。
            # 命中只挂起并留可见回执，不进 failed 回填（#1090 有产出被误杀）。
            if _issue_has_unconsumed_artifacts(_rk, _num):
                _held.append((_rk, _num))
                continue
            _targets.append(_id)
        for _rk, _num in _held:
            _suspend_issue_for_unconsumed(_rk, _num)
        if not _targets:
            if len(rows) < _limit:
                break
            continue
        try:
            with _reconcile_cursor(cursor) as c:
                _ph = ",".join("?" for _ in _targets)
                c.execute(
                    f"UPDATE issue SET status=?, completed_reason=NULL, completed_at=NULL "
                    f"WHERE id IN ({_ph}) AND status IN ({_FAILED_RECONCILE_SOURCE_SQL})",
                    (FAILED_ISSUE_STATUS, *_targets))
                _updated += int(getattr(c, "rowcount", 0) or 0)
                _conn = getattr(c, "connection", None)
                if _conn is not None and hasattr(_conn, "commit"):
                    _conn.commit()
                elif cursor is None:
                    _rt_db.commit()
        except Exception as e:  # noqa: BLE001 - 更新失败仅记日志
            log.warning(f"failed-status reconcile: update failed: {e}")
            break
        if len(rows) < _limit:
            break
    if _updated:
        log.info(f"failed-status reconcile: scanned={_scanned} updated={_updated}")
        # C3 审计（MR !2638 平台复审）：批量把 processing 卡回填为 failed 是
        # 系统态写操作，须可从审计链路追溯「何时、由哪次自愈把卡置失败」，
        # 与用户手工操作/流水线失败回写区分。失败仅告警，不阻断回填。
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_status_failed_backfill",
                      detail={"repo_key": str(repo_key or ""),
                              "updated": int(_updated),
                              "scanned": int(_scanned),
                              "grace_seconds": int(_FAILED_RECONCILE_GRACE_SECONDS),
                              "source": "sweeper_reconcile_failed_issue_statuses"})
        except Exception as _au:  # noqa: BLE001 - 审计失败不阻断状态回填
            log.warning(f"failed-status reconcile: audit log failed: {_au}")
    return {"scanned": _scanned, "updated": _updated}


def _review_checkpoint_invalidated(repo_key: str, issue_number: int) -> bool:
    """Issue #2381：判断 processing 是否由「末节点审核点被 redispatch/回复回落」造成。

    判据：末节点（next in ('done','')）的最新事件已 completed（说明审核点曾置好），
    但 issue 当前 stage 已回落到非末节点（`_resume_issue_waiting` 把 stage 从
    pending_review 回落到 owner_agent）→ 审核点已失效。仅用于 noop 原因码降级分类，
    不改变任何状态。
    """
    try:
        from src.api.session_store import get_issue_stage, get_issue_scene
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _issue_id = f"#{issue_number}"
        _st = get_issue_stage(repo_key, _issue_id) or {}
        _cur = (_st.get("stage") or "").strip()
        if not _cur or _cur in ("done", "pending_review"):
            return False
        _scene = get_issue_scene(repo_key, _issue_id)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _nodes = (get_pipeline_config(_scene_id, repo_key=repo_key) or {}).get("nodes") or []
        _last_ids = set()
        for _n in _nodes:
            _nid = (_n.get("id") or _n.get("tag") or "").strip()
            if _nid and _next_is_last_node(_n.get("next")):
                _last_ids.add(_nid)
        if not _last_ids or _cur in _last_ids:
            return False
        _latest = _issue_latest_event_status_by_agent(repo_key, _issue_id)
        return any(_latest.get(_nid) == "completed" for _nid in _last_ids)
    except Exception:
        return False

def _review_noop_reason(repo_key: str, issue_number: int, target_status: str) -> str:
    """审核动作未命中时回读真实 status 并给出机器可读原因码。

    - `noop:already_target`：已处于目标态（幂等，无需变更）；
    - `noop:terminal`：已完成/已取消，不可再变更；
    - `noop:not_pending_review`：前置态不符（如 awaiting_input/active）；
    - `noop:review_checkpoint_invalidated`：Issue #2381——末节点审核点已因
      redispatch/用户回复 resume 回落而失效（processing 且 stage 已离开末节点）；
    - `noop:error`：回读失败（无行/DB 异常）。
    """
    _cur = _read_issue_status(repo_key, issue_number)
    if not _cur:
        return "noop:error"
    if _cur == target_status:
        return "noop:already_target"
    if _cur in _ISSUE_TERMINAL_STATUSES:
        return "noop:terminal"
    if (target_status == "completed" and _cur == "processing"
            and _review_checkpoint_invalidated(repo_key, issue_number)):
        return "noop:review_checkpoint_invalidated"
    return "noop:not_pending_review"


def _decode_review_pass_record(raw) -> dict:
    if not raw:
        return {}
    try:
        _obj = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return _obj if isinstance(_obj, dict) else {}


def _read_review_pass_record(repo_key: str, issue_number: int, c=None) -> dict:
    """回读 review-pass 最近一次 pass 记录（无记录/列缺失/异常 → 空 dict）。"""
    _sql = "SELECT review_pass_record FROM issue WHERE repo_key=? AND issue_number=?"
    try:
        if c is not None:
            c.execute(_sql, (repo_key, issue_number))
            _row = c.fetchone()
        else:
            with db_lock:
                _cur = _rt_db.cursor()
                _cur.execute(_sql, (repo_key, issue_number))
                _row = _cur.fetchone()
        return _decode_review_pass_record(_row[0] if _row else "")
    except Exception as _e:  # noqa: BLE001 - 老库缺列/读失败不阻断审核决策
        log.debug(f"read review-pass record failed {repo_key}/#{issue_number}: {_e}")
        return {}


def _latest_review_pass_payload(repo_key: str, issue_number: int) -> dict:
    """取该 Issue 最新事件的 payload，用于推导轮次与 head；无事件返回空 dict。"""
    try:
        with db_lock:
            _cur = _rt_db.cursor()
            _cur.execute(
                "SELECT payload FROM events WHERE repo_key=? AND issue_id IN (?,?) "
                "ORDER BY seq DESC LIMIT 1",
                (repo_key, f"#{issue_number}", str(issue_number)))
            _row = _cur.fetchone()
        if not _row or not _row[0]:
            return {}
        _payload = json.loads(_row[0]) if isinstance(_row[0], str) else _row[0]
        return _payload if isinstance(_payload, dict) else {}
    except Exception as _e:  # noqa: BLE001 - 推导失败退化为显式入参
        log.debug(f"read latest event payload failed {repo_key}/#{issue_number}: {_e}")
        return {}


def _review_pass_identity(repo_key: str, issue_number: int, round_number=0,
                          head_sha: str = "") -> tuple[int, str]:
    """推导 pass 记录的幂等身份 `(轮次, head)`：显式入参优先，缺失回退最新事件。"""
    _round = 0
    try:
        _round = int(round_number or 0)
    except (TypeError, ValueError):
        _round = 0
    _head = str(head_sha or "").strip().lower()
    if _round and _head:
        return _round, _head
    _payload = _latest_review_pass_payload(repo_key, issue_number)
    if _payload:
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            derive_reviewed_head_sha, event_round)
        if not _round:
            _round = event_round(_payload)
        if not _head:
            _head = (derive_reviewed_head_sha(_payload) or "").strip().lower()
    return _round, _head


def _same_review_pass_identity(record: dict, round_number: int, head_sha: str) -> bool:
    if not record:
        return False
    try:
        _rec_round = int(record.get("round") or 0)
    except (TypeError, ValueError):
        _rec_round = 0
    _rec_head = str(record.get("head") or "").strip().lower()
    return _rec_round == int(round_number or 0) and _rec_head == str(head_sha or "").strip().lower()


def _review_pass_record_payload(result: str, status: str, evidence: str,
                                waiver: str, round_number: int, head_sha: str) -> dict:
    from datetime import timezone as _tz
    return {
        "result": result,
        "status": status,
        "round": int(round_number or 0),
        "head": str(head_sha or ""),
        "evidence": str(evidence or ""),
        "waiver": str(waiver or ""),
        "at": datetime.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _review_pass_record_text(evidence: str, waiver: str) -> str:
    _text = (evidence or waiver or "").strip()
    return _text[:4000] if _text else "审核通过"

# Issue #656: 自动结单完成原因（区别于 review_passed/user_confirmed 人工确认路径）
_AUTO_FINALIZED_REASON = "auto_finalized"

def _pipeline_last_node_check(repo_key: str, issue_number, agent_type: str) -> bool:
    """完成的 agent 是否为该 issue 流水线末节点（next=='done' 或 next 无下游节点）。"""
    try:
        from src.api.session_store import get_issue_stage, get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config  # 跨域走 owner public
        _issue_id = f"#{issue_number}"
        _st = get_issue_stage(repo_key, _issue_id) or {}
        _cur = (_st.get("stage") or "").strip()
        if _cur != agent_type:
            return False
        _scene = get_issue_scene(repo_key, _issue_id)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _cfg = get_pipeline_config(_scene_id, repo_key=repo_key) or {}
        _nodes = _cfg.get("nodes") or []
        from src.domains.runtime.engine.engine_select import node_matches_agent_role
        # 末节点判定必须按角色（id 或 tag）命中：组织场景 id=org_aggregate/tag=qa，
        # 事件里的 agent_type 是 tag。只比 id 会让 org 场景永远判不出末节点。
        _ids = {(str(_n.get("id") or "").strip()) for _n in _nodes}
        _ids |= {(str(_n.get("tag") or "").strip()) for _n in _nodes}
        _ids.discard("")
        for _n in _nodes:
            if not node_matches_agent_role(_n, agent_type):
                continue
            _next = (_n.get("next") or "").strip()
            if _next_is_last_node(_next):
                return True
            if _next not in _ids:
                # 配置笔误（next 指向不存在节点）不视为末节点，防误触发自动结单
                log.warning(f"pipeline last-node check: next={_next} not in nodes "
                            f"(misconfig?) {repo_key}/#{issue_number} agent={agent_type}")
            return False
        return False
    except Exception as _e:
        log.warning(f"pipeline last-node check failed {repo_key}/#{issue_number}: {_e}")
        return False

def _find_github_mirror_repo_key(repo_key: str) -> str:
    """查找 GitCode 仓库绑定的 GitHub 镜像 repo_key（confirm-done 同款逻辑，#656 复用）。

    managed_repos 表中同一 owner/repo 可能同时存在 gitcode: 和 github: 两条记录，
    通过 full_name 匹配。找不到返回空串。
    """
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.domains.mgmt import public as _mgmt_public_repo
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return ""
        gh_key = f"github:{owner}/{repo}"
        # managed_repos 归 mgmt：命中时返回库里的 repo_key 原值（列序/谓词同原语句）
        return _mgmt_public_repo.repo_key_exists_any(gh_key)
    except Exception as e:
        log.warning(f"find github mirror for {repo_key} failed: {e}")
        return ""

def _issue_latest_event_status_by_agent(repo_key: str, issue_id_tag: str) -> dict:
    """该 issue 每个 agent_type 的最新事件状态（seq 最大者），用于「全部节点 completed」检测。

    兼容 events.issue_id 带/不带 `#` 两种历史形态（同一 issue 归并后取全局最新）。

    Issue #3444：去重留痕（status='skipped'/'deduped'）不参与「最新事件」判定。
    这类行由 append_comment_dedup_event 写入，携带真实 agent_type 仅供审计，
    不代表节点执行进度；若按 MAX(seq) 选中，会把末节点已 completed 的真实状态
    覆盖成 skipped，使 auto-finalize / 审核点检测卡在 noop:node_pending。
    内外层查询都排除，口径与 pipeline_status.is_dedup_leftover_event 一致。
    """
    out = {}
    _num_s = (issue_id_tag or "").strip().lstrip("#")
    if not _num_s:
        return out
    try:
        from src.domains.runtime.pipeline_status import (DEDUP_LEFTOVER_STATUSES,
                                            SYSTEM_TRACE_EVENT_TYPES)
        _leftover = tuple(DEDUP_LEFTOVER_STATUSES)
        _leftover_ph = ",".join("?" for _ in _leftover)
        # 系统留痕（重派/停滞/阻塞）不是执行载体：与 pipeline_status 同口径排除，
        # 否则它会顶替原节点的真实终态（QA #5402 F-2）。
        _scope_e, _scope_e_params = _event_scope_sql(_num_s, "e.")
        _scope_e2, _scope_e2_params = _event_scope_sql(_num_s, "e2.")
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT agent_type, status, seq FROM events e WHERE repo_key=? "
                f"{_scope_e}"
                f"AND e.status NOT IN ({_leftover_ph}) "
                "AND e.seq = (SELECT MAX(seq) FROM events e2 "
                "WHERE e2.repo_key=e.repo_key AND e2.agent_type=e.agent_type "
                f"{_scope_e2}"
                f"AND e2.status NOT IN ({_leftover_ph}))",
                (repo_key, *_scope_e_params, *_leftover,
                 *_scope_e2_params, *_leftover))
            for _ag, _st, _seq in c.fetchall():
                if _ag:
                    _st = _st or ""
                    _prev = out.get(_ag)
                    # 极端双形态并存时按 seq 最大者取
                    if _prev is None or _seq >= _prev[1]:
                        out[_ag] = (_st, _seq)
        return {k: v[0] for k, v in out.items()}
    except Exception as _e:
        log.warning(f"auto-finalize: latest event status query failed {repo_key}/{issue_id_tag}: {_e}")
        return out

def _event_scope_sql(num_s: str, alias: str = "") -> tuple:
    """``events`` 范围谓词的单一出处：``issue_id`` 双形态（带/不带 ``#``）+ 排除系统留痕。

    返回 ``(sql, params)``：``sql`` 以 ``AND`` 起头可直接拼进已有 ``WHERE``；``alias``
    传列前缀（``"e."`` / ``"e2."``），``params`` 按 ``?`` 的出现顺序排列。系统留痕
    （重派/停滞/阻塞）不是执行载体，混进来会顶替原节点的真实终态。
    """
    _trace = tuple(SYSTEM_TRACE_EVENT_TYPES)
    _ph = ",".join("?" for _ in _trace)
    _sql = (f"AND {alias}issue_id IN (?, ?) "
            f"AND {alias}event_type NOT IN ({_ph}) ")
    return _sql, (f"#{num_s}", num_s, *_trace)


def _claim_pending_review_stage(repo_key: str, issue_number, owner_agent: str) -> tuple:
    """把 stage 条件写成 ``pending_review``，返回 ``(landed, notify)`` 两个判据。

    ``landed``：本次是否真的把 stage 写成 ``pending_review``（返回值与补偿动作依赖它）。
    ``notify``：本次是否应发待审核通知。

    判据与写入落在同一条语句里（``stage<>'pending_review'``），不先读后写，并发收口
    不会各自读到旧 stage 各发一次。写入异常时 ``landed=False`` 而 ``notify=True``：
    下一次收口因 stage 已离开末棒角色不会再走到这里，漏发无法补偿；重复投递只会在
    *同一进程、90 秒窗口内*被通知侧 ``_DEDUPE`` 吸收，跨进程或超窗口不兜底——宁可
    重发也不漏发。
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET stage='pending_review', owner_agent=? "
                "WHERE repo_key=? AND issue_number=? AND COALESCE(stage,'')<>'pending_review'",
                (owner_agent, repo_key, issue_number))
            _rt_db.commit()
            _flipped = c.rowcount > 0
            # 这条写入是「首次进入待审核」的权威判据，留痕不能指望 setter 代偿
            # （setter 失败正是本判据要覆盖的场景）。
            log.info(f"[im-notify] pending_review stage claim "
                     f"{'flipped' if _flipped else 'already-pending'} "
                     f"{repo_key}/#{issue_number}")
            return _flipped, _flipped
    except Exception as _e:  # noqa: BLE001 - 未落地但按已翻转处理，宁重发不漏发
        log.warning(f"[im-notify] pending_review stage claim failed, "
                    f"notify anyway {repo_key}/#{issue_number}: {_e}")
        return False, True


def _finalize_review_summary(repo_key: str, issue_number, agent_type: str) -> tuple:
    """末节点全绿收口时的待审核通知正文（结论摘要 + PR 引用）。

    取该 Issue 末棒（``agent_type``）自己最新一条 completed 事件的结论：优先
    ``structured_output.conclusion``，缺失时退回 ``result``；两条来源合成后统一在
    ``_FINALIZE_REVIEW_SUMMARY_MAX_CHARS`` 处截断并加省略号。PR 号取同一事件 payload
    的 ``pull_request.number``。
    任何解析失败一律降级为空串/空引用，兜底文案由调用方决定。

    ``issue_number`` 保持平台原生形态（数字或 gitee 字符串 ident），编号归一走
    ``_issue_num_or_ident``，不得再 ``int()`` 强转——ident 强转必抛且被吞，通知正文归空。
    事件查询与 ``_issue_latest_event_status_by_agent`` 同口径：``issue_id`` 兼容带/不带
    ``#`` 两种历史形态，并排除 ``SYSTEM_TRACE_EVENT_TYPES``（系统留痕不是执行载体）。
    """
    import json as _json
    from src.api.session_store import _issue_num_or_ident
    _summary, _refs = "", ""
    _num = _issue_num_or_ident(issue_number)
    if _num is None:
        return _summary, _refs
    _num_s = str(_num)
    _scope_sql, _scope_params = _event_scope_sql(_num_s)
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT structured_output, result, payload FROM events "
                "WHERE repo_key=? AND status='completed' "
                f"{_scope_sql} AND agent_type=? "
                "ORDER BY seq DESC LIMIT 1",
                (repo_key, *_scope_params, agent_type))
            _row = c.fetchone()
    except Exception as _e:  # noqa: BLE001 - 通知正文失败不得影响收口
        log.warning(f"[im-notify] finalize review summary read failed "
                    f"{repo_key}/#{issue_number}: {_e}")
        return _summary, _refs
    if not _row:
        return _summary, _refs
    try:
        _so = _json.loads(_row[0] or "{}") if _row[0] else {}
        if isinstance(_so, dict):
            _summary = str(_so.get("conclusion") or "").strip()
    except Exception as _e:  # noqa: BLE001 - 解析损坏只降级，但要留证
        log.warning(f"[im-notify] review summary parse failed (structured_output) "
                    f"{repo_key}/#{issue_number}: {_e}")
        _summary = ""
    if not _summary:
        _summary = str(_row[1] or "").strip()
    if len(_summary) > _FINALIZE_REVIEW_SUMMARY_MAX_CHARS:
        _summary = (_summary[: _FINALIZE_REVIEW_SUMMARY_MAX_CHARS - 1].rstrip() + "…")
    try:
        _pl = _json.loads(_row[2] or "{}") if _row[2] else {}
        _pr = (_pl.get("pull_request") or {}).get("number") if isinstance(_pl, dict) else None
        if _pr:
            _refs = f"PR #{_pr}"
    except Exception as _e:  # noqa: BLE001 - 解析损坏只降级，但要留证
        log.warning(f"[im-notify] review summary parse failed (payload) "
                    f"{repo_key}/#{issue_number}: {_e}")
        _refs = ""
    # 角色 tag 是内部枚举，用户可见正文只给结论；标题与引导语由
    # `_run_pending_review_notify` 承担，空正文时它回落「请审核确认交付结果」。
    return _summary, _refs


def finalize_issue_to_pending_review(repo_key: str, issue_id: str, agent_type: str,
                                     source: str = "pipeline") -> str:
    """末节点完成后把需求推进到「待人工确认」（不再自动结单）。

    人工闸口径（需求确认只能由人做）：末节点全绿时只写
    ``status=pending_review`` + ``stage=pending_review``，不写 completed、不关 VCS Issue；
    VCS 关单与 completed 只发生在人工 confirm-done（routes/issues.py）。
    失败/QA 拦截分支维持原有「回退 pending_review」语义。

    触发条件（全部满足才推进）：
    - 完成的 agent == issue 当前 stage，且该节点为流水线末节点（next=='done' 或无下游）；
    - 该 issue 全部流水线节点最新事件均 completed（无 running/dispatched），且无 failed 阻断；
    - issue.status 非 pending_review（显式待人工确认场景不自动结单，保留 confirm done 人工路径）。

    迁移：status→pending_review、stage→pending_review（completed_reason/at 清空）。

    有 failed 阻断时同样回退 stage=pending_review（保留 Issue #51 人工确认语义）。

    返回："pending_review" / "pending_review_fallback" / "noop:<reason>"（幂等可重入）。
    """
    try:
        _num_s = (issue_id or "").strip().lstrip("#")
        # S75/D102-O：字符串 ident（gitee "IKTVZQ"）合法——只拒伪 issue_id（#pr_...）、
        # 空、0；数字与字符串 ident 原生保形（原 isdigit 门槛把 gitee 全族拒成 noop:not_issue，
        # 自动结单永远不触发）。
        if not _num_s or _num_s == "0" or _num_s.startswith("pr_"):
            return "noop:not_issue"          # PR 订阅伪 issue_id（#pr_...）等非真实 Issue
        _num = _native_issue_number(_num_s)
        _tag = f"#{_num_s}"

        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                      (repo_key, _num))
            _row = c.fetchone()
        _status = (_row[0] if _row else "") or ""
        if not _row:
            return "noop:no_issue_row"
        if _status in ("completed", "cancelled"):
            # 补偿对齐：status=completed 但 stage 未到 done（历史 set_issue_stage 失败残留）
            # → 读 status 反向对齐 stage（幂等，失败仅记日志，不改变 noop 语义）
            if _status == "completed":
                try:
                    from src.api.session_store import get_issue_stage_name, set_issue_stage
                    if (get_issue_stage_name(repo_key, _tag) or "") != "done":
                        log.info(f"Issue #656: compensate stage=done for completed "
                                 f"{repo_key}/{_tag}")
                        set_issue_stage(repo_key, _tag, "done", "agent")
                except Exception as _se:
                    log.warning(f"auto-finalize compensate stage=done failed "
                                f"{repo_key}/{_tag}: {_se}")
            return "noop:terminal"
        if _status == "pending_review":
            return "noop:pending_review"      # 显式待人工确认（confirm done 路径），不自动结单

        if not _pipeline_last_node_check(repo_key, _num, agent_type):
            return "noop:not_last_node"

        # 「全部节点 completed + 无阻断」检测：每个流水线节点的最新事件
        from src.api.session_store import get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config  # 跨域走 owner public
        _scene = get_issue_scene(repo_key, _tag)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _nodes = (get_pipeline_config(_scene_id, repo_key=repo_key) or {}).get("nodes") or []
        # 事件 agent_type 记的是角色（tag）；组织场景 id != tag，必须用角色对齐，
        # 否则会把 org_aggregate 误判成一直「未完成」。
        _node_ids = [(_n.get("tag") or _n.get("id") or "").strip() for _n in _nodes]
        _node_ids = [n for n in _node_ids if n]
        _latest = _issue_latest_event_status_by_agent(repo_key, _tag)
        for _nid in _node_ids:
            _st = _latest.get(_nid)
            if _st in ("running", "dispatched", "pending"):
                return f"noop:node_running:{_nid}"
            if _st == "failed":
                # 阻断 → 回退 pending_review，等待人工确认（Issue #51 语义保留给异常场景）
                # Issue #2419 修复项 2（#2419 移植）：回退即进入审核点，须推待审核通知
                # （复用 #1211 stage 包装器，review_points 指明失败节点供用户拍板）。
                from src.domains.runtime.issues_center import set_issue_stage_with_pending_review_notify
                set_issue_stage_with_pending_review_notify(
                    repo_key, _tag, "pending_review", agent_type,
                    review_points=f"流水线节点 {_nid} 执行失败，任务已回退至待审核（人工确认路径），"
                                  f"请确认后续处理方式")
                log.info(f"Issue #656: node {_nid} failed → pending_review "
                         f"(manual confirm path) {repo_key}/{_tag}")
                if _nid == "qa":
                    # Issue #1739：qa 失败保留失败原因与关联 PR，便于回流修复
                    # 走统一入口，以节点失败语义标注（与其余门禁点口径一致）
                    try:
                        from src.domains.runtime.qa_gate import gate_or_annotate
                        gate_or_annotate(repo_key, _num,
                                         node_failure={"status": _st,
                                                       "reason": "qa 节点失败"})
                    except Exception as _qe:
                        log.warning(f"qa gate annotation failed {repo_key}/{_tag}: {_qe}")
                return "pending_review_fallback"
            if _st != "completed":
                return f"noop:node_pending:{_nid}"

        # Issue #1739 + #1963（arch 基线移植）：收尾前统一 QA 结论门禁；拦截后必须落
        # pending_review，否则卡片停在原 stage（既进不了待审核列，也无人被通知）。
        # 我方能力保留：命中失败仍返回 qa_failed_blocked[*] 语义（调用方依赖该返回值）。
        try:
            from src.domains.runtime.qa_gate import gate_or_annotate
            _qa_info = gate_or_annotate(repo_key, _num)
            if _qa_info.get("blocked"):
                # 门禁只推进 stage、不改 status，「首次进入待审核」就是触达判据：
                # 由 _claim_pending_review_stage 的条件写给出，不另做先读后写。
                _claim_landed, _first_pending = _claim_pending_review_stage(
                    repo_key, _num, agent_type)
                _stage_ok = True
                try:
                    from src.api.session_store import set_issue_stage
                    try:
                        set_issue_stage(repo_key, _tag, "pending_review", agent_type)
                    except Exception as _se:
                        log.warning(f"Issue #1963: qa blocked → pending_review failed "
                                    f"{repo_key}/{_tag}: {_se}, retry once")
                        try:
                            set_issue_stage(repo_key, _tag, "pending_review", agent_type)
                        except Exception as _se2:
                            _stage_ok = False
                            log.warning(f"Issue #1963: qa blocked → pending_review retry failed "
                                        f"{repo_key}/{_tag}: {_se2} (compensated on next event)")
                except Exception as _ie:
                    _stage_ok = False
                    log.warning(f"Issue #1963: pending_review staging unavailable: {_ie}")
                # 同口径触达：门禁拦截后需求同样停在待审核列，首次翻转即调度一次；
                # 通知失败只记日志，不改门禁返回值。
                # 判据只认 claim 的翻转结果：setter 失败只影响返回值与日志，
                # 否则 stage 已被 claim 写成 pending_review 而本次又不发，
                # 下一次 claim 返回 False，这条通知就永久丢了。
                if _first_pending:
                    try:
                        _schedule_pending_review_notify(
                            repo_key, _num,
                            "QA 门禁未通过，交付结果待人工判断（需求已转入待人工确认）", "")
                        log.info(f"[im-notify] qa blocked → pending_review notify scheduled "
                                 f"{repo_key}/{_tag} (seq={_qa_info.get('event_seq')})")
                    except Exception as _ne:  # noqa: BLE001 - 通知失败不得影响门禁结论
                        log.warning(f"[im-notify] qa blocked notify failed "
                                    f"{repo_key}/{_tag}: {_ne}")
                # 返回值只认真实写入：claim 命中（_claim_landed）时 setter 失败不代表
                # 「未落库」；claim 异常时 stage 并未落地，仍按写入失败回报。
                _stage_ok = _stage_ok or _claim_landed
                log.info(f"Issue #1739: qa failed → pending_review "
                         f"{repo_key}/{_tag} (seq={_qa_info.get('event_seq')}, stage_ok={_stage_ok})")
                return "qa_failed_blocked" if _stage_ok else "qa_failed_blocked_stage_error"
        except Exception as _qe:
            # 门禁自身异常 fail-open，不阻断正常收尾（与原关闭链路一致）
            log.warning(f"Issue #1739: qa gate check failed (fail-open) "
                        f"{repo_key}/{_tag}: {_qe}")

        # 条件齐备 → 推进到待人工确认（幂等：仅可变状态放行；不写 completed、不关 VCS）
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL, completed_at=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_FINALIZE_SOURCE_SQL})",
                (repo_key, _num))
            _rt_db.commit()
            _changed = c.rowcount > 0
        if not _changed:
            return "noop:not_mutable"
        try:
            from src.api.session_store import set_issue_stage
            set_issue_stage(repo_key, _tag, "pending_review", source or "pipeline")
        except Exception as _se:
            # UPDATE 与 set_issue_stage 非原子 → 立即补偿重试一次，仍失败仅记日志
            log.warning(f"finalize stage=pending_review failed {repo_key}/{_tag}: {_se}, retry once")
            try:
                set_issue_stage(repo_key, _tag, "pending_review", source or "pipeline")
            except Exception as _se2:
                log.warning(f"finalize stage=pending_review retry failed {repo_key}/{_tag}: {_se2} "
                            f"(will be compensated on next event)")
        # done 通知已按用户裁定移除（2026-12-07）：全链完成不再发 IM 推送。
        # 待审核触达：状态首次翻转到 pending_review 时，经显式 pending-review 端点同款
        # 通道调度一次（_changed 即首次；重复置入在上面走 noop:pending_review 提前返回），
        # 正文带末棒结论与 PR 引用。通知失败只记日志，不回滚收口。
        try:
            _rp, _refs = _finalize_review_summary(repo_key, _num, agent_type)
            # 空正文时给一条事实而非引导语：卡片头的「请审核确认以下交付审核点」
            # 已由包装器承担，正文再复述同一诉求只会占掉篇幅。
            _schedule_pending_review_notify(repo_key, _num, _rp or "本次结论未能读取", _refs)
            log.info(f"[im-notify] finalize→pending_review notify scheduled "
                     f"{repo_key}/{_tag} (agent={agent_type})")
        except Exception as _ne:  # noqa: BLE001 - 通知失败不得回滚收口
            log.warning(f"[im-notify] finalize→pending_review schedule failed "
                        f"{repo_key}/{_tag}: {_ne}")
        log.info(f"last-node finalize -> pending_review {repo_key}/{_tag} by {source} "
                 f"(agent={agent_type})")
        return "pending_review"
    except Exception as _e:
        log.warning(f"finalize to pending_review failed {repo_key}/{issue_id}: {_e}")
        return "noop:error"

def _persist_review_pass_record(c, repo_key: str, issue_number: int, result: str,
                               status: str, evidence: str, waiver: str,
                               round_number: int, head_sha: str) -> bool:
    """在同一事务内写入可回读的 pass 快照（review_points 正文 + 结构化记录）。"""
    _payload = _review_pass_record_payload(
        result, status, evidence, waiver, round_number, head_sha)
    c.execute(
        "UPDATE issue SET review_points=?, review_pass_record=? "
        "WHERE repo_key=? AND issue_number=?",
        (_review_pass_record_text(evidence, waiver),
         json.dumps(_payload, ensure_ascii=False, separators=(",", ":")),
         repo_key, issue_number))
    return c.rowcount > 0


def _review_pass(repo_key: str, issue_number: int, target: str = "processing",
                 evidence: str = "", pr_number: int = 0, waiver: str = "",
                 round_number: int = 0, head_sha: str = "") -> str:
    """Agent 判定用户通过审核（幂等）。Issue #1211（#1211 移植）：passed_done 且关联
    PR open 时挂钩「📮 有 PR 待合入」通知（evidence 即 QA 结论摘要，pr_number 显式透传）。"""
    _out = _review_pass_inner(repo_key, issue_number, target, evidence, waiver,
                              round_number, head_sha)
    if _out == "passed_done":
        try:
            _fire_notify_coro(_pr_pending_merge_notify_task(
                repo_key, issue_number, evidence or "", int(pr_number or 0)))
        except Exception as _e:
            log.warning(f"Issue #1211: review-pass pr pending-merge notify schedule failed: {_e}")
    return _out


def _review_pass_inner(repo_key: str, issue_number: int, target: str = "processing",
                       evidence: str = "", waiver: str = "",
                       round_number: int = 0, head_sha: str = "") -> str:
    """原 _review_pass 本体（#1211 拆分：外壳挂钩通知，本函数纯状态机）。

    - target=done：**拒绝**。需求完成只能由人工确认（confirm-done / admin-confirm-done），
      agent 没有任何终态通道；返回 ``noop:agent_finalize_forbidden``（路由转 400）。
    - target=processing：pending_review → processing（继续流水线）；
      末节点触达时无下游可续 → 归一为 pending_review（待人工确认），而不是 done。
    - 无论状态是否已迁移，命中语义都写一条可回读 pass 记录（review_points 正文 +
      review_pass_record JSON，含轮次/head/evidence/时间/结果）；同一 issue+轮次+head
      重复调用返回 ``noop:already_persisted``，不产生第二条记录。
    - 未命中 → `noop:already_target|terminal|not_pending_review|error`（Issue #1599：
      回读真实 status 后分类，调用方据此给出 changed=false + 真实 status + 原因码）。
    """
    try:
        if str(target or "").strip().lower() == "done":
            log.warning(f"Issue review-pass: agent tried to finalize "
                        f"{repo_key}/#{issue_number} -> rejected (human confirm only)")
            return "noop:agent_finalize_forbidden"
        _round, _head = _review_pass_identity(
            repo_key, issue_number, round_number, head_sha)
        # Issue #1739：末节点走到「待确认」前仍过一次 QA 结论门禁，但只用于标注/记录——
        # 人工闸下 AI 不再自动收尾，QA 失败不能把人挡在待确认列之外（否则卡片停在原
        # stage，既进不了待审核也无人被通知）。人工确认时自行判断 QA 结论。
        _qa_info: dict | None = None
        if _is_last_stage_node(repo_key, issue_number):
            try:
                from src.domains.runtime.qa_gate import gate_or_annotate
                _qa_info = gate_or_annotate(repo_key, issue_number)
                if _qa_info.get("blocked"):
                    log.info(f"Issue #1739: qa failed → still route to pending_review "
                             f"(human decides) {repo_key}/#{issue_number}")
            except Exception as _qe:
                log.warning(f"Issue #1739: qa gate check failed (fail-open) "
                            f"{repo_key}/#{issue_number}: {_qe}")
                _qa_info = {}
        if _is_last_stage_node(repo_key, issue_number):
            # 末节点 + processing → 归一 pending_review（无下游可续，等人工确认；不再 done）
            _out = ""
            with db_lock:
                c = _rt_db.cursor()
                _prior = _read_issue_status(repo_key, issue_number, c=c)
                if _prior == "pending_review":
                    if _same_review_pass_identity(
                            _read_review_pass_record(repo_key, issue_number, c=c),
                            _round, _head):
                        _out = "noop:already_persisted"
                    elif _persist_review_pass_record(
                            c, repo_key, issue_number, "pending_review",
                            "pending_review", evidence, waiver, _round, _head):
                        _rt_db.commit()
                        _out = "pending_review"
                    else:
                        _out = "noop:error"
                elif _prior in _PENDING_REVIEW_SOURCE_STATUSES:
                    c.execute(
                        "UPDATE issue SET status='pending_review', completed_reason=NULL, completed_at=NULL "
                        "WHERE repo_key=? AND issue_number=? AND status=?",
                        (repo_key, issue_number, _prior))
                    if c.rowcount > 0:
                        _persist_review_pass_record(
                            c, repo_key, issue_number, "pending_review",
                            "pending_review", evidence, waiver, _round, _head)
                        _rt_db.commit()
                        _out = "pending_review"
                    else:
                        _out = "__noop_reason__"
                else:
                    _out = "__noop_reason__"
            if _out == "pending_review":
                from src.api.session_store import set_issue_stage
                set_issue_stage(repo_key, f"#{issue_number}", "pending_review", "agent")
                log.info(f"Issue review-pass normalized last-node -> pending_review: "
                         f"{repo_key}/#{issue_number} evidence={evidence[:60]}")
                return _out
            if _out == "__noop_reason__":
                return _review_noop_reason(repo_key, issue_number, "pending_review")
            return _out
        _out = ""
        with db_lock:
            c = _rt_db.cursor()
            _prior = _read_issue_status(repo_key, issue_number, c=c)
            if _prior == "processing":
                if _same_review_pass_identity(
                        _read_review_pass_record(repo_key, issue_number, c=c),
                        _round, _head):
                    _out = "noop:already_persisted"
                elif _persist_review_pass_record(
                        c, repo_key, issue_number, "passed_processing",
                        "processing", evidence, waiver, _round, _head):
                    _rt_db.commit()
                    _out = "passed_processing"
                else:
                    _out = "noop:error"
            elif _prior == "pending_review":
                c.execute(
                    "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                    "WHERE repo_key=? AND issue_number=? AND status='pending_review'",
                    (repo_key, issue_number))
                if c.rowcount > 0:
                    _persist_review_pass_record(
                        c, repo_key, issue_number, "passed_processing",
                        "processing", evidence, waiver, _round, _head)
                    _rt_db.commit()
                    _out = "passed_processing"
                else:
                    _out = "__noop_reason__"
            else:
                _out = "__noop_reason__"
        if _out == "passed_processing":
            log.info(f"Issue review-pass(processing): {repo_key}/#{issue_number} evidence={evidence[:60]}")
            return _out
        if _out == "__noop_reason__":
            return _review_noop_reason(repo_key, issue_number, "processing")
        return _out
    except Exception as _e:
        log.warning(f"review_pass failed {repo_key}/#{issue_number}: {_e}")
        return "noop:error"

def _review_reject(repo_key: str, issue_number: int, target: str = "processing",
                   reason: str = "") -> str:
    """Agent 判定用户未通过审核（幂等）：`pending_review → processing|awaiting_input` 打回/转澄清。

    返回 `rejected_processing|rejected_awaiting_input`（命中）；未命中返回
    `noop:already_target|terminal|not_pending_review|error`（Issue #1599：回读真实 status 分类，
    不再以 `noop` 冒充 `status=pending_review`）。
    """
    try:
        _t = target if target in ("processing", "awaiting_input") else "processing"
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"UPDATE issue SET status=?, completed_reason=NULL, completed_at=NULL "
                "WHERE repo_key=? AND issue_number=? AND status='pending_review'",
                (_t, repo_key, issue_number))
            _rt_db.commit()
            _changed = c.rowcount > 0
        if _changed:
            log.info(f"Issue review-reject({_t}): {repo_key}/#{issue_number} reason={reason[:60]}")
            # Issue #2419 修复项 2：打回转澄清是审核点状态变化，须主动触达用户（❓ 待澄清卡片）。
            _questions = (f"审核未通过，Agent 需要你补充信息后继续：{(reason or '').strip()}").rstrip("：")
            maybe_notify_review_point_status(repo_key, issue_number, _t, _questions)
            return f"rejected_{_t}"
        return _review_noop_reason(repo_key, issue_number, _t)
    except Exception as _e:
        log.warning(f"review_reject failed {repo_key}/#{issue_number}: {_e}")
        return "noop:error"

def _get_issue_subtask_mode(repo_key: str, issue_number: int) -> int:
    """从 issue_state 读取 is_subtask_mode（任务创建时同步）。
    子任务（有 parent_issue_id）也算多任务模式。"""
    from src.api.session_store import get_issue_stage
    issue_id = f"#{issue_number}"
    state = get_issue_stage(repo_key, issue_id) or {}
    if state.get("is_subtask_mode"):
        return 1
    # 有 parent_issue_id 的子任务也算多任务模式
    parent = state.get("parent_issue_id", "") or ""
    if parent and str(parent).replace("#", "").strip():
        return 1
    return 0

def _get_issue_parent_id(repo_key: str, issue_number: int) -> str:
    """从 issue_state 读取 parent_issue_id（文本，如 "#20"；空=普通任务）。"""
    from src.api.session_store import get_issue_stage
    issue_id = f"#{issue_number}"
    state = get_issue_stage(repo_key, issue_id) or {}
    return (state.get("parent_issue_id") or "").strip()

def _get_issue_parent(repo_key: str, issue_number: int):
    """从 issue_state 读取 parent_issue_id 并归一（数字→int；IK* 字符串原样保留，
    与 parent_issue_id（TEXT）双列同源不分叉）。"""
    parent = _get_issue_parent_id(repo_key, issue_number)
    parent_num = str(parent).replace("#", "").strip()
    if not parent_num:
        return 0
    if parent_num.isdigit():
        return int(parent_num)
    # issue-ident（IK*）：保留原生形态（issue.parent_issue_number 列可存 TEXT）
    return parent_num

def _get_issue_title(repo_key: str, issue_number: int) -> str:
    """取该 issue 的真实标题（零 API 调用）。

    依次来自 events 表最新事件、issue_opened 事件 payload、本地 issue 表。
    跳过 title 为事件类型名（如 issue_opened/issue_updated）或 A2A 占位标题的行，
    这些不是 Issue 真实标题。本地建档但没有 events 行的需求由 issue 表兜底。
    """
    _EVENT_TYPE_NAMES = {
        "issue_opened", "issue_updated", "issue_comment", "issue_labeled",
        "issue_closed", "push", "tag_created", "release_created",
        "pull_request_opened", "pull_request_updated", "pull_request_merged",
        "note_hook_pr", "vod_signal", "a2a_event", "build_start", "build_failure",
        "deploy_start", "deploy_failure", "deploy_finish",
    }
    def _is_placeholder(t):
        return not t or t in _EVENT_TYPE_NAMES or t.startswith("A2A:") or t.startswith("A2A (订阅):")
    with runtime_read(_rt_db) as c:
        try:
            row = _issue_repo.select_latest_event_title(c, repo_key, f"#{issue_number}")
            if row:
                t = row[0] or ""
                if not _is_placeholder(t):
                    return t
            # payload 兜底：从 issue_opened 事件的 payload 中提取真实标题
            prow = _issue_repo.select_issue_opened_payload(c, repo_key, f"#{issue_number}")
            if prow:
                import json as _json
                try:
                    _pl = _json.loads(prow[0] or "{}")
                except Exception:
                    _pl = {}
                _obj = _pl.get("object_attributes", {})
                _iss = _pl.get("issue", {})
                _pt = ""
                if isinstance(_obj, dict):
                    _pt = _obj.get("title", "") or ""
                if not _pt and isinstance(_iss, dict):
                    _pt = _iss.get("title", "") or ""
                if _pt and not _is_placeholder(_pt):
                    return _pt
            # 本地需求表兜底：Grape 内创建的需求可能没有 events 行，
            # issue.title 与需求详情页同源，「去对话」头部据此显示需求名称。
            c.execute(
                "SELECT title FROM issue WHERE repo_key=? AND issue_number=? "
                "AND COALESCE(title,'')!='' ORDER BY id ASC LIMIT 1",
                (repo_key, issue_number)
            )
            irow = c.fetchone()
            if irow and not _is_placeholder(irow[0] or ""):
                return (irow[0] or "").strip()
            return ""
        except Exception:
            return ""

def _build_task_context_message(title: str, task_description: str, repo_key: str, issue_number: int) -> str:
    """构建写入会话的任务上下文消息（用户侧可见）"""
    lines = [f"📋 任务分配 · Issue #{issue_number}"]
    lines.append(f"仓库: {repo_key}")
    if title:
        lines.append(f"Issue 标题: {title}")
    lines.append("")
    lines.append(f"任务描述: {task_description}")
    lines.append("")
    lines.append("请在下方与我沟通处理进度，或提出疑问。")
    return "\n".join(lines)

def _vcs_issue_url(repo_key: str, issue_number: int) -> str:
    """repo_key → VCS Issue 公开页 URL（gitcode/github/gitlab 分流）。

    无编号 / 坏仓库（缺 owner 或 repo）→ ''。未知 provider 前缀 → 默认 GitCode。
    """
    from src.kernel.repo_key import split_owner_repo, issue_web_url
    if not issue_number:
        return ""
    owner, repo = split_owner_repo(repo_key)
    if not owner or not repo:
        return ""
    # D16/S26：host/路径统一从平台卡派生（新平台自动正确）
    return issue_web_url(str(repo_key), issue_number)

def _build_notify_actions(repo_key: str, issue_number: int, conv_id: str) -> list:
    """通知卡快捷按钮：进入任务会话（cmd 直达）+ 查看 Issue（VCS 公开页只读）。

    设计：docs/weekly-05/feishu-notification-card-quick-actions-design.md。
    """
    _iss = f"#{issue_number}" if issue_number else ""
    actions = [{
        "tag": "button",
        "text": {"tag": "plain_text", "content": "💬 进入任务会话"},
        "value": {"cmd": "/task-open", "repo_key": repo_key,
                  "issue_number": _iss, "conv_id": conv_id or ""},
    }]
    _url = _vcs_issue_url(repo_key, issue_number)
    if _url:
        actions.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "查看 Issue ↗"},
            "url": _url,
        })
    return actions

_IM_NOTIFY_TEMPLATES = {
    "task": "blue",
    "awaiting": "orange",
    "pending_review": "red",
    "pr_pending_merge": "green",  # Issue #1211（#1211 移植）：PR 待合入绿卡
}

_IM_NOTIFY_TITLES = {
    "task": "📋 信息知会",
    "awaiting": "❓ 需求待澄清",
    "pending_review": "🔎 需求待审核",
    "pr_pending_merge": "📮 有 PR 待合入",  # Issue #1211（#1211 移植）
}

def _build_notify_fields(repo_key: str, issue_number: int) -> list:
    """通知卡结构化键值对字段：仓库 / Issue（带 VCS 链接）/ 需求标题（替代纯文本行，移动端对齐更好）。"""
    from src.kernel.repo_key import from_repo_key
    _iss = f"#{issue_number}" if issue_number else ""
    _iss_link = ""
    if _iss:
        _url = _vcs_issue_url(repo_key, issue_number)
        if _url:
            _iss_link = f"[{_iss}]({_url})"
    _title = _get_issue_title(repo_key, issue_number) or "—"
    return [
        {"is_short": True, "text": {"tag": "lark_md", "content": f"**📦 仓库**\n{from_repo_key(repo_key) or '—'}"}},
        {"is_short": True, "text": {"tag": "lark_md", "content": f"**🎯 Issue**\n{_iss_link or '—'}"}},
        {"is_short": False, "text": {"tag": "lark_md", "content": f"**📌 需求标题**\n{_title}"}},
    ]

def _notify_note() -> str:
    """通知卡底部时间戳（灰字注释）。"""
    return f"发送时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}"

_IM_NOTIFY_COUNTERS: dict[str, int] = {}

def _im_notify_counter(key: str) -> None:
    """通知计数器（cluster-im-lease-stability-design.md §3.3）。"""
    _IM_NOTIFY_COUNTERS[key] = _IM_NOTIFY_COUNTERS.get(key, 0) + 1

def get_im_notify_counters() -> dict:
    return dict(_IM_NOTIFY_COUNTERS)

def _im_notify_begin(ntype: str, repo_key, issue_number, user_id, open_id, ctx):
    _im_notify_counter("attempted")
    _ctx_name = getattr(ctx, "name", "") if ctx else ""
    log.info(f"[im-notify] type={ntype} repo={repo_key} issue=#{issue_number} "
             f"user={user_id} open_id={open_id or ''} ctx={_ctx_name or 'none'}")

def _im_notify_skip(ntype: str, issue_number, user_id, ctx, open_id):
    if not ctx:
        _reason = "no_ctx"
    elif not open_id:
        _reason = "no_openid"
    else:
        _reason = "no_api"
    _im_notify_counter(f"skipped_{_reason}")
    log.warning(f"[im-notify] type={ntype} issue=#{issue_number} user={user_id} reason={_reason}")

async def _run_notify_event(ctx, api, user_id: str, conv_id: str, open_id: str,
                            kind: str, text: str, repo_key: str, issue_number: int,
                            issue_title: str = "", pr_titles=None,
                            conv_note_text: str = ""):
    """统一通知协程（Issue #6139）：写会话模板 + 全渠道扇出 + 统一降级计数。

    三族（task / awaiting / pending_review）此前各有一份协程，会话模板与降级口径
    重复维护易漂移；现在只有这一份实现——模板写入与扇出由
    ``notify_issue_event_async`` 统一承担，计数口径也只在这里维护一处。
    """
    try:
        _im_notify_begin(kind, repo_key, issue_number, user_id, open_id, ctx)
        from src.domains.runtime.im.notify import notify_issue_event_async
        _res = await notify_issue_event_async(
            repo_key, issue_number, kind, text, user_id=user_id, conv_id=conv_id,
            issue_title=issue_title, pr_titles=pr_titles, conv_note_text=conv_note_text)
        if _res.get("sent"):
            _im_notify_counter("sent_ok")
        else:
            _im_notify_counter("sent_failed")
            # Issue #2419 移植可观测口径：无任何渠道配置（no_ctx 等价形态）单独计数。
            # 三族必须同口径：有渠道但发送失败只计 sent_failed，不得并进 skipped_no_ctx。
            if not (_res.get("failed") or _res.get("skipped")):
                _im_notify_counter("skipped_no_ctx")
            log.warning(f"[im-notify] {kind}: no channel delivered "
                        f"(sent={_res.get('sent')} failed={_res.get('failed')} "
                        f"skipped={_res.get('skipped')})")
    except Exception as e:
        log.warning(f"[im-notify] {kind} _run_notify_event error: {e}")


async def _run_notify(ctx, api, user_id: str, conv_id: str, open_id: str,
                      task_description: str, repo_key: str, issue_number: int, cfg: dict):
    """任务分配通知（适配器，Issue #6139）：仅静态模板消息 + 通知，不跑 LLM/ChatAgent。

    §十 原则：ChatAgent 只在用户真实回复消息时执行；任务分配/通知不得触发 opencode/stream，
    也不注入用户个人 token 用于 GitCode 写操作（见 agent-tasks-direct-create-binding-fix-design.md §10.4）。
    """
    notify_text = (f"你有一条新任务待处理。\n\n{task_description}"
                   if (task_description or "").strip() else "你有一条新任务待处理。")
    await _run_notify_event(
        ctx, api, user_id, conv_id, open_id, "task", notify_text, repo_key, issue_number,
        conv_note_text="请到任务中心『去对话』查看并处理。你的第一条回复将创建会话。")


async def _run_awaiting_notify(ctx, api, user_id: str, conv_id: str, open_id: str,
                               questions: str, repo_key: str, issue_number: int, cfg: dict,
                               issue_title: str = ""):
    """待澄清通知（适配器，Issue #6139）：解析 PR 标题后交统一入口。

    进入 awaiting_input 的语义就是「等用户输入」，必须主动触达用户；fd：本人 chat bot（open_id 为 app 级）。
    issue_title / PR 标题（正文里带 PR 号时 best-effort 取）让卡片说清问的是哪份需求。
    """
    _pr_titles = await asyncio.to_thread(_resolve_pr_titles, repo_key, questions)
    notify_text = (f"Agent 需要你补充以下信息：\n\n{questions}"
                   if (questions or "").strip() else "Agent 需要你补充信息。")
    await _run_notify_event(
        ctx, api, user_id, conv_id, open_id, "awaiting", notify_text, repo_key, issue_number,
        issue_title=issue_title, pr_titles=_pr_titles, conv_note_text=questions)


async def _run_pending_review_notify(ctx, api, user_id: str, conv_id: str, open_id: str,
                                     review_points: str, references: str,
                                     repo_key: str, issue_number: int, cfg: dict,
                                     issue_title: str = ""):
    """待审核通知（适配器，Issue #6139）：解析 PR 标题后交统一入口。

    进入 pending_review 的语义就是「交付审核点请用户拍板」，必须主动触达用户；本机本人 chat bot（open_id 为 app 级）。
    带 issue 标题；references/review_points 里出现 PR 号时再补 PR 标题（best-effort，取不到就只留编号）。
    """
    _refs_suffix = (f"\n\n参考: {references}" if (references or "").strip() else "")
    _pr_titles = await asyncio.to_thread(_resolve_pr_titles, repo_key,
                                         references, review_points)
    notify_text = (f"请审核确认以下交付审核点：\n\n{review_points}{_refs_suffix}"
                   if (review_points or "").strip() else "请审核确认交付结果。")
    await _run_notify_event(
        ctx, api, user_id, conv_id, open_id, "pending_review", notify_text,
        repo_key, issue_number, issue_title=issue_title, pr_titles=_pr_titles,
        conv_note_text=f"{review_points}{_refs_suffix}")


# 派生通知任务强引用：asyncio 只弱引用 Task，不留引用会被 GC 掉；异常则只剩
# "Task exception was never retrieved" 一行，投递是否成功无法复盘（Issue #4295 复审）。
_NOTIFY_TASKS: set = set()


async def _notify_without_foreground_budget(coro):
    """派生通知任务：显式关闭前台 db_lock 等锁预算（Issue #4295 第 2 轮复审 Required）。

    ``asyncio.Task`` 在创建时**复制当前 ContextVars**，所以在 HTTP 请求里派生的通知
    任务会继承 ``path_var`` → ``acquire_budget_s()`` 给它的 db_lock 等锁套上
    ``DB_LOCK_ACQUIRE_TIMEOUT_S``（默认 5s）。而通知投递本身要做多次 DB 往返（目标
    解析 / conv 兜底建 / 本人 bot 凭证 / 写 outbox），拥塞窗口里超预算是常态；此时
    响应早已发出（进不了 503 处理器）、任务又无人回收异常 → 审核点通知**静默丢失**。

    本包装在任务自己的 context 里把预算关掉：``foreground_lock_budget(0)`` 只写任务
    复制出来的那份 ContextVar（await 不跨 context），等待真实持锁方即可 —— 与 #4295
    把通知移出 ``with db_lock`` 之前的「同线程无界等锁」语义一致。三条派发路径
    （``create_task`` / ``run_coroutine_threadsafe`` / ``asyncio.run``）都先过这一层。
    """
    with foreground_lock_budget(0):
        return await coro


def _reap_notify_task(task) -> None:
    """通知任务收尾：解除强引用；未预期异常显式记日志（不再只剩 never-retrieved）。"""
    _NOTIFY_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception as e:  # pragma: no cover - 任务未结束时取异常会抛
        log.warning(f"[im-notify] background notify state unreadable: {e}")
        return
    if exc is not None:
        log.warning(f"[im-notify] background notify failed: {exc}")


def _fire_notify_coro(coro) -> None:
    """通知协程 fire-and-forget 调度：有事件循环 → create_task（不阻塞端点）；
    无（worker 线程/同步上下文）→ run_coroutine_threadsafe 投递回主 loop 执行。

    直接 asyncio.run 会新建事件循环，而 IM 共享 aiohttp ClientSession 绑定主 loop
    → 跨 loop 抛 "Timeout context manager should be used inside a task"（token
    获取失败 → no token available → 卡片静默丢失）。与 chat.py
    _dispatch_push_to_main_loop 同款修复：投递回 BotManager 保存的主 loop。
    无主 loop（测试/启动异常）→ 兜底本线程 asyncio.run（同步可断言）。

    无论走哪条路径，载荷都先包进 ``_notify_without_foreground_budget``：派生任务不得
    继承请求线程的 db_lock 等锁预算（见该函数 docstring）。"""
    coro = _notify_without_foreground_budget(coro)
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is not None:
        task = running_loop.create_task(coro)
        _NOTIFY_TASKS.add(task)
        task.add_done_callback(_reap_notify_task)
        return
    # 2026-12-08（#6139 现场实测）两处修复：
    # ① BotManager 无 .loop 属性——旧代码 getattr(bm,"loop") 恒 None → 每次都掉进
    #   asyncio.run 兜底；
    # ② asyncio.run 会新建一次性 loop 跑协程，而通知协程内部用共享 aiohttp
    #   ClientSession（绑定主 loop）→ 跨 loop 调用报 "Event loop is closed"、
    #   卡片静默丢失（awaiting_input 实测复现，且会污染 session 的 loop 绑定）。
    # 处置：从 feishu ws 引擎拿真正的主 loop（channel adapter 存有绑定的 loop），
    # 投 run_coroutine_threadsafe；拿不到则记日志放弃（不再 asyncio.run 硬跑）。
    loop = None
    try:
        # 主 loop 探测（v3，2026-12-08）：FeishuAsync 客户端按 app_id 缓存于
        # engine_wiring._FEISHU_APIS（session 绑定主 loop）；ws channel 侧
        # BotContext 也持有 api 引用。逐层探测直到拿到带 loop 的 session。
        from src.domains.runtime.im import engine_wiring as _ew
        for _api in (getattr(_ew, "_feishu_api_cache", {}) or {}).values():
            _sess = getattr(_api, "_session", None)
            _lp = getattr(_sess, "_loop", None) if _sess else None
            if _lp is not None and _lp.is_running():
                loop = _lp
                break
        if loop is None:
            # v3 补充（2026-12-08）：supervisor.start() 在主 loop 上运行并把 loop 存
            # self._loop——这是 ws 长连接真正的事件循环，最可靠的主 loop 引用。
            from src.api import main as _api_main
            _sup = getattr(getattr(_api_main, "im_engine", None), "supervisor", None)
            _lp = getattr(_sup, "_loop", None)
            if _lp is not None and _lp.is_running():
                loop = _lp
    except Exception as _le:
        log.debug(f"[im-notify] main loop probe failed: {_le}")
    if loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.add_done_callback(
                lambda f: log.warning(f"[im-notify] background notify failed: {f.exception()}")
                if not f.cancelled() and f.exception() else None)
            return
        except Exception as e:
            log.warning(f"[im-notify] notify dispatch to main loop failed: {e}")
            return
    # 兜底 v6（第 4 轮审查整改）：当前线程 asyncio.run 同步跑完（恢复 #4295 的
    # 「同步上下文也完成投递」语义——线程安全的 DB 载荷照常送达）。
    # 共享 aiohttp session 的生产载荷在此路径会抛 attached-to-different-loop——
    # 该异常发生在本兜底自建的一次性 loop 上，不污染主 session 绑定；捕获记日志。
    # 生产侧这类协程的可靠投递已由 outbox 同步入队路径承接（maybe_notify /
    # _notify_terminal_failure），此处兜底仅为非 session 载荷保留。
    try:
        asyncio.run(coro)
    except Exception as _re:
        log.warning(f"[im-notify] sync-loop fallback notify failed (payload may bind "
                    f"a shared aiohttp session to the main loop): {_re}")


def _issue_status_by_tag(repo_key: str, issue_id: str) -> str:
    """按 issue_id（#N/N）读 issue.status（查询失败/无行 → ''）。"""
    try:
        _num = int(str(issue_id or "").lstrip("#"))
        if not _num:
            return ""
        with db_lock:
            c = db.cursor()
            row = _issue_repo.select_issue_status_by_tag(c, repo_key, _num)
        return (row[0] if row else "") or ""
    except Exception:
        return ""


def _schedule_pending_review_notify(repo_key: str, issue_number: int | str,
                                    review_points: str, references: str = ""):
    """缺口 2（Issue #1211）：解析 issue 归属用户通知目标 → 调度 _run_pending_review_notify。

    复用显式 pending-review 端点同款链路（_resolve_issue_notify_targets + fire-and-forget），
    best-effort：解析/调度失败仅日志。``issue_number`` 接受数字与 gitee 字符串 ident，
    编号归一走 ``_issue_num_or_ident``。
    """
    try:
        # gitee 字符串 ident 会流经末节点收口：编号归一走 _issue_num_or_ident，
        # int() 强转对 ident 必抛并被此处 except 吞掉 → 待审核通知静默不发。
        from src.api.session_store import _issue_num_or_ident
        _num = _issue_num_or_ident(issue_number)
        if _num is None:
            return
        targets = _resolve_issue_notify_targets(repo_key, _num)
        _fire_notify_coro(_run_pending_review_notify(
            targets["ctx"], targets["api"], targets["user_id"], targets["conv_id"],
            targets["open_id"], review_points or "请审核确认交付结果", references or "",
            repo_key, _num, targets["cfg"],
            targets.get("title") or ""))
    except Exception as e:
        log.warning(f"[im-notify] schedule pending-review notify {repo_key}#{issue_number} failed: {e}")


def _schedule_awaiting_notify(repo_key: str, issue_number: int, questions: str):
    """Issue #2419：awaiting_input 状态变化通知调度（复用 #1211 目标解析 + fire-and-forget）。

    与 _schedule_pending_review_notify 同链路：_resolve_issue_notify_targets（本人 chat bot
    open_id / conv 兜底建 / cfg）→ _run_awaiting_notify（❓ 需求待澄清 orange 卡片 + 会话模板）。
    best-effort：解析/调度失败仅日志。
    """
    try:
        _num = int(issue_number or 0)
        if not _num:
            return
        targets = _resolve_issue_notify_targets(repo_key, _num)
        _fire_notify_coro(_run_awaiting_notify(
            targets["ctx"], targets["api"], targets["user_id"], targets["conv_id"],
            targets["open_id"], questions or "Agent 需要你补充信息。",
            repo_key, _num, targets["cfg"],
            targets.get("title") or ""))
    except Exception as e:
        log.warning(f"[im-notify] schedule awaiting notify {repo_key}#{issue_number} failed: {e}")


def maybe_notify_review_point_status(repo_key: str, issue_number: int, new_status: str,
                                     text: str = "") -> None:
    """Issue #2419 修复项 2：任务进入审核点状态（pending_review / awaiting_input）统一事件分发。

    状态事件 → 飞书卡片的扩覆盖入口：调用方在确认「状态真实变更」后调用（幂等由各入口
    UPDATE WHERE 排除当前状态保证，重复置入 0 行不触发——沿用 #1211 机制，防通知风暴）。
    - new_status == "pending_review" → 🔎 需求待审核（red，review_points=text）
    - new_status == "awaiting_input" → ❓ 需求待澄清（orange，questions=text）
    其他状态 no-op。best-effort：失败仅日志，不阻断调用方主流程。

    2026-12-08（#6139 现场）：async 端点（pending-review/awaiting-input 路由）有
    running loop → create_task 正常；但同步端点（PUT /status 走线程池）依赖
    _fire_notify_coro 的主 loop 探测——多轮实测拿不到（wiring cache 懒 session /
    im_engine 引用链不通），awaiting 卡片反复静默丢失。改为同步入 outbox
    （enqueue_user_notify：落库即返回，outbox 消费者在主 loop 上发卡），
    两种端点形态都不再依赖调用方的 loop 上下文。
    """
    try:
        _num = int(issue_number or 0)
        if not _num or new_status not in ("pending_review", "awaiting_input"):
            return
        from src.domains.runtime.im.notify import enqueue_user_notify
        # dedupe=False → INSERT OR REPLACE：状态通知的幂等守卫在调用方
        # （cur != ns 真实变更才进来），outbox 同单号历史终态行（expired/failed）
        # 不应吞掉新一次的真实状态变更（否则 pending_review↔processing 往返后
        # 第二次置位永远无卡）。事件桶单号机制覆盖 handoff_alert 的跨周期场景，
        # 普通状态通知走 replace 直发。
        if new_status == "pending_review":
            _text = (f"审核点：{text or '请审核确认交付结果'}")
            enqueue_user_notify(_resolve_notify_uid(repo_key, _num), "pending_review",
                                _text, repo_key=repo_key, issue_number=_num, dedupe=False)
        else:
            _text = (f"Agent 需要你补充以下信息：\n\n{text or 'Agent 需要你补充信息。'}")
            enqueue_user_notify(_resolve_notify_uid(repo_key, _num), "awaiting",
                                _text, repo_key=repo_key, issue_number=_num, dedupe=False)
    except Exception as e:
        log.warning(f"[im-notify] review-point dispatch {repo_key}#{issue_number}->{new_status} failed: {e}")


def _resolve_notify_uid(repo_key: str, issue_number: int):
    """状态通知收件人：issue 归属 user_id（拿不到时 0 → enqueue 静默跳过）。"""
    try:
        c = _rt_db.cursor()
        c.execute("SELECT user_id FROM issue WHERE repo_key=? AND issue_number=?",
                  (repo_key, issue_number))
        row = c.fetchone()
        return row[0] if row and row[0] else 0
    except Exception:
        return 0


def set_issue_stage_with_pending_review_notify(repo_key: str, issue_id: str, stage: str,
                                               owner_agent: str, review_points: str = "",
                                               references: str = "", **kwargs) -> None:
    """缺口 2（Issue #1211）：set_issue_stage 调用点包装——stage 流转到 pending_review
    且状态真实变更时，调度待审核通知（复用显式端点同款 _run_pending_review_notify）。

    其余语义与 session_store.set_issue_stage 完全一致（**kwargs 透传 a2a_seq/assignee）。
    设计决策（Spec）：不在 session_store 内统一 hook（避免反向依赖 im 层），由
    a2a/webhook（webhook.py）与 flow/reset（events.py）调用点显式换用本包装。

    「仅真实变更时」双重守卫：
    - stage 之前不是 pending_review（重复置入不重复打扰）；
    - issue.status 经 set_issue_stage 同步后为 pending_review（awaiting_input/completed 等
      被同步排除保持原状的路径不通知）。
    """
    from src.api.session_store import set_issue_stage, get_issue_stage_name
    try:
        _prev_stage = (get_issue_stage_name(repo_key, issue_id) or "")
    except Exception:
        _prev_stage = ""
    _status_before = _issue_status_by_tag(repo_key, issue_id)
    set_issue_stage(repo_key, issue_id, stage, owner_agent, **kwargs)
    try:
        if stage != "pending_review" or _prev_stage == "pending_review":
            return
        _status_after = _issue_status_by_tag(repo_key, issue_id)
        if _status_after == "pending_review" and _status_before != "pending_review":
            _num = int(str(issue_id or "").lstrip("#") or 0)
            if _num:
                log.info(f"[im-notify] stage→pending_review real change {repo_key}#{_num}, "
                         f"schedule review notify")
                _schedule_pending_review_notify(repo_key, _num, review_points, references)
    except Exception as e:
        log.warning(f"[im-notify] pending-review stage notify hook {repo_key}/{issue_id} failed: {e}")



# ===== PR 待合入通知（Issue #1211，#1211 移植自 weekly-1102-zrr）=====

# Issue #1211：(repo_key, pr_number, issue_number) 待合入通知幂等去重集合（进程级，QA 复审/双路径不重复轰炸）。
_PR_PENDING_MERGE_NOTIFIED: set = set()
_PR_PENDING_MERGE_SET_CAP = 10000
# open PR 扫描分页参数与单 issue 通知上限（防大仓库误轰炸）
_PR_SCAN_PAGE_SIZE = 50
_PR_SCAN_MAX_PAGES = 4
_PR_NOTIFY_MAX_PER_ISSUE = 3


def _pr_pending_merge_dedup_mark(repo_key: str, pr_number: int,
                                 issue_number: int = 0) -> bool:
    """(repo_key, pr_number, issue_number) 已通知 → True；首次记账返回 False。

    以 PR × Issue 为键：同一对账组合连续巡检只留一条（Issue #6615），同一 PR
    关联多个 Issue 时每个 Issue 仍各拿到一次通知。
    """
    key = (repo_key, int(pr_number), int(issue_number or 0))
    if key in _PR_PENDING_MERGE_NOTIFIED:
        return True
    if len(_PR_PENDING_MERGE_NOTIFIED) >= _PR_PENDING_MERGE_SET_CAP:
        _PR_PENDING_MERGE_NOTIFIED.clear()
        log.info("[im-notify] pr pending-merge dedup set capped, cleared")
    _PR_PENDING_MERGE_NOTIFIED.add(key)
    return False


def _pr_vcs_client(repo_key: str):
    """repo_key → VcsApiClient（bot token；解析失败/无 token → None，不抛出）。"""
    try:
        from src.kernel.repo_key import parse_repo_key
        provider, owner, repo = parse_repo_key(repo_key)
        if not owner or not repo:
            return None
        token = ""
        if provider == "github":
            from src.domains.mgmt.public import get_github_token as _get_gh
            token = _get_gh(repo_key=repo_key) or ""
        else:
            from src.domains.mgmt.public import get_repo_bot_token as _get_gc
            token = _get_gc(repo_key=repo_key) or ""
        if not token:
            log.info(f"[im-notify] pr client repo={repo_key} reason=no_bot_token")
            return None
        from src.domains.runtime.vcs.api_client import VcsApiClient
        return VcsApiClient(provider, token, owner, repo)
    except Exception as e:
        log.warning(f"[im-notify] pr client repo={repo_key} failed: {e}")
        return None


def _pr_ref_of(side) -> str:
    """head/base 兼容提取（dict.ref / dict.label / 裸字符串）。"""
    if isinstance(side, dict):
        return str(side.get("ref") or side.get("label") or "")
    return str(side or "")


def _pr_web_url_fallback(provider: str, owner: str, repo: str, pr_number: int) -> str:
    if not (owner and repo and pr_number):
        return ""
    from src.kernel.repo_key import pr_web_url
    try:
        repo_key = f"{provider}:{owner}/{repo}" if provider else f"{owner}/{repo}"
        return pr_web_url(repo_key, pr_number)
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "PR web URL derivation failed provider=%s repo=%s/%s: %s",
            provider, owner, repo, exc)
        return ""


def _pr_info_from(pr: dict, provider: str, owner: str, repo: str) -> dict:
    """VCS PR 原始 dict → 通知用 pr_info（number/title/url/head/base）。"""
    _n = pr.get("number") or pr.get("iid") or 0
    try:
        _n = int(_n)
    except Exception:
        _n = 0
    _url = str(pr.get("html_url") or "").strip()
    if not _url:
        _url = _pr_web_url_fallback(provider, owner, repo, _n)
    return {"number": _n, "title": str(pr.get("title") or ""), "url": _url,
            "head": _pr_ref_of(pr.get("head")), "base": _pr_ref_of(pr.get("base"))}


# 一次通知最多补 2 条 PR 标题：待澄清/待审核正文通常只引用 0~2 个 PR，
# 每条要多打一次远端 PR 详情（客户端超时 15s），上限 2 把最坏耗时钉在两次调用内。
_PR_TITLE_LOOKUP_MAX = _NOTIFY_PR_TITLE_FIELDS_MAX
_PR_TITLE_LINE_MAX = 120      # 「#号 + 标题」整行上限，超出截断（卡片再按字段宽度二次裁剪）


def _pr_nums_from_notify_text(*texts) -> list:
    """通知正文里的 PR 号（「PR #123」/ pulls/123 / merge_requests/123 / !123），保序去重有界。"""
    import re as _re
    nums: list = []
    for t in texts:
        for m in _re.finditer(r"(?:pulls?/|merge_requests/|PR\s*#?|!)(\d{1,6})",
                              str(t or ""), _re.IGNORECASE):
            n = int(m.group(1))
            if n and n not in nums:
                nums.append(n)
    return nums[:_PR_TITLE_LOOKUP_MAX]


def _resolve_pr_titles(repo_key: str, *texts) -> list:
    """从通知正文解析 PR 号 → 取 PR 标题（best-effort：无号/无 token/远端失败都返回空）。

    仅用于「待澄清 / 待审核」通知卡片补一行 PR 标题，绝不阻塞主流程：
    正文里没有 PR 号时连 VCS 客户端都不建。
    """
    try:
        nums = _pr_nums_from_notify_text(*texts)
        if not nums:
            return []
        client = _pr_vcs_client(repo_key)
        if client is None:
            return []
        out: list = []
        for n in nums:
            try:
                detail = client.get_pr(int(n))
            except Exception as e:  # noqa: BLE001 - best effort, remote errors only drop the title
                log.warning(f"[im-notify] pr title lookup #{n} error: {e}")
                continue
            if not isinstance(detail, dict) or detail.get("error"):
                continue
            _t = str(detail.get("title") or "").strip()
            out.append((f"#{n} {_t}".strip())[:_PR_TITLE_LINE_MAX])
        return out
    except Exception as e:  # noqa: BLE001 - never block a notification on title lookup
        log.warning(f"[im-notify] resolve pr titles repo={repo_key} failed: {e}")
        return []


def _pr_related_issue_nums(pr: dict) -> set:
    """PR ↔ Issue 关联信号（结构化关联 + PR 标题，正文不参与）。

    由 `issue_ref_filter.extract_pr_issue_nums` 单点解析：`issues` 数组、
    `inner_issue_nums` 编码串、源分支 `issue-N` 三者取并集，再叠加 PR 标题中的
    `#N`（经 Issue #728 上下文过滤，代码块内不算），并排除 PR 自身编号以防同号碰撞。

    PR 正文里的 `#N` 是背景引用，会混入被巡检关闭的旧 PR 号与同号 PR/Issue；以它
    推断关联单会把对账事件派发到无关 Issue（Issue #6615），故正文一律不参与判定。
    `delivery_verify` 与 405 回退复用同一解析，正文引用同样不构成匹配依据。
    """
    nums = set()
    try:
        if not isinstance(pr, dict):
            return nums
        from src.domains.runtime.vcs.issue_ref_filter import extract_pr_issue_nums
        nums.update(extract_pr_issue_nums(pr))
    except Exception:
        pass
    return nums


def _pr_related_issue_refs(pr: dict) -> set:
    """PR ↔ Issue 关联编号（``int | str``）：结构化信号 + 标题 + 正文。

    与 ``_pr_related_issue_nums``（纯数字、正文不参与、供对账派发）并列：交付核实
    要按平台原生形态匹配 gitee 字母数字 ident（``#IL2G9R``），数字平台结果与旧函数
    一致。正文参与是本函数的契约（Spec #6748：关联声明可能只写在 PR 正文），派发
    路径仍走旧函数，不据此把事件派发到无关 Issue（Issue #6615）。PR 自身编号排除，
    避免同号碰撞。
    """
    refs: set = set()
    if not isinstance(pr, dict):
        return refs
    try:
        from src.domains.runtime.vcs.issue_ref_filter import (
            extract_related_issue_refs, extract_structured_pr_issue_refs)
        refs.update(extract_structured_pr_issue_refs(pr))
        refs.update(extract_related_issue_refs(str(pr.get("title") or "")))
        refs.update(extract_related_issue_refs(str(pr.get("body") or "")))
    except Exception:
        return refs
    try:
        own = int(pr.get("number") or 0)
    except (TypeError, ValueError):
        own = 0
    return {ref for ref in refs if ref != own}


def _find_open_prs_for_issue(client, issue_number: int) -> list:
    """扫描仓库 open PR 列表，返回与 issue 关联的 PR（分页有界，best-effort）。"""
    matched = []
    try:
        for _page in range(1, _PR_SCAN_MAX_PAGES + 1):
            resp = client.list_prs(state="open", page=_page, per_page=_PR_SCAN_PAGE_SIZE)
            if isinstance(resp, dict):
                if resp.get("error"):
                    log.warning(f"[im-notify] list prs failed: {resp.get('error')}")
                break
            prs = [p for p in (resp or []) if isinstance(p, dict)]
            for pr in prs:
                if issue_number in _pr_related_issue_nums(pr):
                    matched.append(pr)
            if len(prs) < _PR_SCAN_PAGE_SIZE:
                break
    except Exception as e:
        log.warning(f"[im-notify] find open prs failed: {e}")
    return matched[:_PR_NOTIFY_MAX_PER_ISSUE]


def _safe_int(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def _pr_change_stats(client, pr_number: int) -> dict:
    """PR 变更统计（files/additions/deletions；失败返回零值不阻断）。"""
    stats = {"files": 0, "additions": 0, "deletions": 0}
    try:
        resp = client.get_pr_files(pr_number)
        if isinstance(resp, list):
            files = [f for f in resp if isinstance(f, dict)]
            stats["files"] = len(files)
            for f in files:
                stats["additions"] += _safe_int(f.get("additions"))
                stats["deletions"] += _safe_int(f.get("deletions"))
        elif isinstance(resp, dict) and resp.get("error"):
            log.warning(f"[im-notify] pr files #{pr_number} failed: {resp.get('error')}")
    except Exception as e:
        log.warning(f"[im-notify] pr files #{pr_number} error: {e}")
    return stats


def _build_pr_pending_merge_fields(repo_key: str, issue_number: int, pr_info: dict,
                                   qa_summary: str) -> list:
    """PR 待合入通知卡字段：基础三件套（仓库/Issue/标题）+ PR 链接/分支/增删行数/QA 结论。"""
    fields = _build_notify_fields(repo_key, issue_number)
    _n = pr_info.get("number") or 0
    _url = (pr_info.get("url") or "").strip()
    _pr_link = f"[#{_n}]({_url})" if (_n and _url) else (f"#{_n}" if _n else "—")
    _head = (pr_info.get("head") or "").strip() or "—"
    _base = (pr_info.get("base") or "").strip() or "—"
    fields.append({"is_short": True, "text": {"tag": "lark_md",
                   "content": f"**📮 PR**\n{_pr_link}"}})
    fields.append({"is_short": True, "text": {"tag": "lark_md",
                   "content": f"**🌿 分支**\n{_head} → {_base}"}})
    fields.append({"is_short": True, "text": {"tag": "lark_md",
                   "content": f"**📁 变更**\n{pr_info.get('files', 0)} 文件 "
                              f"+{pr_info.get('additions', 0)}/-{pr_info.get('deletions', 0)}"}})
    _qa = (qa_summary or "").strip()
    if _qa:
        fields.append({"is_short": False, "text": {"tag": "lark_md",
                       "content": f"**✅ QA 结论**\n{_qa}"}})
    return fields


def _build_pr_pending_merge_actions(repo_key: str, issue_number: int, conv_id: str,
                                     pr_url: str) -> list:
    """PR 待合入快捷按钮：基础两件套（进入会话/查看 Issue）+ 查看 PR。"""
    actions = _build_notify_actions(repo_key, issue_number, conv_id)
    if pr_url:
        actions.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "查看 PR ↗"},
            "url": pr_url,
        })
    return actions


def _build_pr_pending_merge_conv_message(pr_info: dict, qa_summary: str,
                                         repo_key: str, issue_number: int) -> str:
    """会话兜底模板消息（无 chat bot / 发送失败时任务会话仍可见）。"""
    from src.kernel.repo_key import from_repo_key
    _n = pr_info.get("number") or 0
    _url = (pr_info.get("url") or "").strip()
    lines = [f"📮 PR #{_n} 待合入 · Issue #{issue_number}"]
    lines.append(f"仓库: {from_repo_key(repo_key) or '—'}")
    lines.append(f"分支: {(pr_info.get('head') or '—')} → {(pr_info.get('base') or '—')}")
    lines.append(f"变更: {pr_info.get('files', 0)} 文件"
                 f"（+{pr_info.get('additions', 0)} / -{pr_info.get('deletions', 0)}）")
    if _url:
        lines.append(f"PR 链接: {_url}")
    _qa = (qa_summary or "").strip()
    if _qa:
        lines.append("")
        lines.append(f"QA 结论：{_qa}")
    lines.append("")
    lines.append("QA 已通过，请到仓库完成人工合入。")
    return "\n".join(lines)


async def _run_pr_pending_merge_notify(ctx, api, user_id: int, conv_id: str, open_id: str,
                                       pr_info: dict, qa_summary: str,
                                       repo_key: str, issue_number: int, cfg: dict):
    """PR 待合入通知（Issue #1211）：QA 通过且关联 PR open 待人工合入时主动触达。

    与 _run_pending_review_notify 同规约：仅静态模板消息 + 飞书卡片，不触发 ChatAgent / 不跑 LLM。
    兜底：未配置 chat bot / 发送失败 → 任务会话仍写入「📮 PR #n 待合入」模板消息（add_message 路径）。
    """
    try:
        if conv_id:
            try:
                _tpl = _build_pr_pending_merge_conv_message(pr_info, qa_summary, repo_key, issue_number)
                add_message(conv_id, "agent", _tpl)
                log.info(f"Issue #1211: PR pending-merge template written to conv={conv_id}")
            except Exception as e:
                log.warning(f"Issue #1211: PR pending-merge template write failed: {e}")

        _im_notify_begin("pr_pending_merge", repo_key, issue_number, user_id, open_id, ctx)
        if open_id and api and ctx:
            _n = pr_info.get("number") or 0
            notify_text = f"QA 已通过，PR #{_n} 待人工合入。"
            _qa = (qa_summary or "").strip()
            if _qa:
                notify_text += f"\n\n{_qa}"
            try:
                await api.send_card_to_user(
                    ctx, open_id, notify_text, title=_IM_NOTIFY_TITLES["pr_pending_merge"],
                    template=_IM_NOTIFY_TEMPLATES["pr_pending_merge"],
                    actions=_build_pr_pending_merge_actions(
                        repo_key, issue_number, conv_id, (pr_info.get("url") or "").strip()),
                    fields=_build_pr_pending_merge_fields(repo_key, issue_number, pr_info, qa_summary),
                    note=_notify_note())
                _im_notify_counter("sent_ok")
            except Exception as e:
                _im_notify_counter("sent_failed")
                log.warning(f"Issue #1211: PR pending-merge feishu failed: {e}")
        else:
            _im_notify_skip("pr_pending_merge", issue_number, user_id, ctx, open_id)
    except Exception as e:
        log.warning(f"Issue #1211: _run_pr_pending_merge_notify error: {e}")


async def _pr_pending_merge_notify_task(repo_key: str, issue_number: int,
                                        qa_summary: str, pr_number_hint: int):
    """async 包装：VCS 发现挪出事件循环（端点路径不阻塞 loop）。"""
    await asyncio.to_thread(maybe_notify_prs_pending_merge, repo_key, issue_number,
                            qa_summary, pr_number_hint)


def maybe_notify_prs_pending_merge(repo_key: str, issue_number: int,
                                   qa_summary: str = "", pr_number_hint: int = 0) -> int:
    """Issue #1211 挂钩点：QA 通过/自动结单后检测关联 open PR → 调度「📮 有 PR 待合入」通知。

    - pr_number_hint>0（review-pass 端点显式透传）→ 直接取 PR 详情，state open 才通知；
      =0 → 扫描仓库 open PR 列表按关联匹配（结构化 `issues`/`inner_issue_nums`/源分支
      `issue-N` 与标题 `#N`；正文不参与）。
    - (repo_key, pr_number, issue_number) 进程级去重：同一 PR × Issue 复审/双路径不重复
      （skipped_duplicate 计数），同一 PR 关联多个 Issue 时各通知一次。
    - 无关联 open PR → skipped_no_open_pr；无 bot token → skipped_no_client。
    - 全链 best-effort：任一步失败仅日志，不影响调用方主流程。返回本次调度通知的 PR 数。
    """
    scheduled = 0
    try:
        from src.kernel.repo_key import to_repo_key, parse_repo_key
        repo_key = to_repo_key(repo_key)
        _num = int(issue_number or 0)
        if not _num:
            return 0
        client = _pr_vcs_client(repo_key)
        if client is None:
            _im_notify_counter("skipped_no_client")
            return 0
        provider, owner, repo = parse_repo_key(repo_key)
        candidates = []
        if pr_number_hint:
            try:
                detail = client.get_pr(int(pr_number_hint))
            except Exception as e:
                log.warning(f"[im-notify] get pr #{pr_number_hint} error: {e}")
                detail = {}
            if isinstance(detail, dict) and not detail.get("error") \
                    and str(detail.get("state") or "").lower() in ("open", "opened"):
                candidates = [detail]
            else:
                log.info(f"[im-notify] pr pending-merge hint #{pr_number_hint} not open, skip")
        else:
            candidates = _find_open_prs_for_issue(client, _num)
        if not candidates:
            _im_notify_counter("skipped_no_open_pr")
            return 0
        _qa = (qa_summary or "").strip()[:500]
        targets = _resolve_issue_notify_targets(repo_key, _num)
        for pr in candidates:
            pr_info = _pr_info_from(pr, provider, owner, repo)
            if not pr_info["number"]:
                continue
            if _pr_pending_merge_dedup_mark(repo_key, pr_info["number"], _num):
                _im_notify_counter("skipped_duplicate")
                log.info(f"[im-notify] pr pending-merge duplicate skip "
                         f"repo={repo_key} pr=#{pr_info['number']}")
                continue
            pr_info.update(_pr_change_stats(client, pr_info["number"]))
            _fire_notify_coro(_run_pr_pending_merge_notify(
                targets["ctx"], targets["api"], targets["user_id"], targets["conv_id"],
                targets["open_id"], pr_info, _qa, repo_key, _num, targets["cfg"]))
            scheduled += 1
        return scheduled
    except Exception as e:
        log.warning(f"[im-notify] maybe_notify_prs_pending_merge {repo_key}#{issue_number} error: {e}")
        return scheduled



def _resolve_issue_notify_targets(repo_key: str, issue_number: int) -> dict:
    """issue 归属用户的通知目标解析（复用 pending-review 显式端点同款链路）。

    issue 行（user_id/assignee/title/conversation_id）→ conv 兜底建/复用 →
    open_id（user_id 优先，assignee 兜底）→ 本人 chat bot ctx/api → cfg。
    任一步失败仅日志，字段保持默认空值（runner 走 skip 可观测路径）。
    """
    out = {"user_id": 0, "assignee": "", "title": "", "conv_id": "", "open_id": "",
           "ctx": None, "api": None, "cfg": {}}
    try:
        # 三库拓扑修复（#6139 现场排查 2026-12-08）：issue 表归 runtime 域，
        # 此前用 session_manager.db（mgmt 进程下连 mgmt 库）→ 查必空 → user_id=0
        # → 状态通知被静默 skip。改走 _rt_db（runtime 域连接，同文件惯例）。
        c = _rt_db.cursor()
        c.execute("SELECT user_id, assignee, title, conversation_id FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (repo_key, issue_number))
        row = c.fetchone()
        if not row:
            return out
        out["user_id"] = row[0] or 0
        out["assignee"] = row[1] or ""
        out["title"] = row[2] or ""
        out["conv_id"] = row[3] or ""
        _uid_ok = str(out["user_id"] or "").strip() not in ("", "0")  # arch11 D105: user_id 为 UUID 串
        if _uid_ok and not out["conv_id"]:
            conv_id = _ensure_task_conversation(out["user_id"], repo_key, issue_number,
                                                out["title"], "", write_context_on_reuse=False)
            if conv_id:
                out["conv_id"] = conv_id
                try:
                    with db_lock:
                        c = db.cursor()
                        c.execute("UPDATE issue SET conversation_id=? WHERE repo_key=? AND issue_number=?",
                                  (conv_id, repo_key, issue_number))
                        db.commit()
                except Exception:
                    pass
        out["open_id"] = (_get_feishu_open_id_by_user_id(out["user_id"])
                          if _uid_ok else "") or _get_feishu_open_id(out["assignee"], repo_key)
        try:
            from src.api import main as api_main
            bm = api_main.bot_manager
            if bm:
                out["ctx"] = _resolve_user_chat_bot(bm, out["user_id"])
                out["api"] = bm.api
        except Exception:
            pass
        if _uid_ok:
            try:
                out["cfg"] = get_chat_config(out["user_id"]) or {}
            except Exception:
                out["cfg"] = {}
    except Exception as e:
        log.warning(f"[im-notify] resolve targets {repo_key}#{issue_number} failed: {e}")
    return out


def _resolve_user_chat_bot(bm, user_id: str):
    """按用户 chat_agent_session.im_app_id 取其本人 chat bot（open_id 为 app 级，须用本人 bot 发送）。

    旧 IM 下线 A2 M2：凭证来源从 legacy BotManager 内存表改为 grape_t_channel_installation；
    入参 bm 保留仅为了旧调用点兼容，**不再使用**。
    用户未配置本人 bot → 返回 None（不通知，不回落他人 bot，避免命名空间不匹配静默失败）。
    """
    from src.domains.runtime.im.engine_wiring import get_active_installation
    inst = get_active_installation("user", owner_user_id=str(user_id), channel_type="feishu")
    if not inst:
        log.info(f"[im-notify] resolve user={user_id} reason=no_installation")
        return None
    cfg = inst.get("config") or {}
    app_id, secret = str(cfg.get("app_id", "")), str(cfg.get("app_secret", ""))
    if not app_id or not secret:
        log.warning(f"[im-notify] resolve user={user_id} reason=empty_credential")
        return None
    from src.domains.runtime.im.feishu_async import BotContext
    log.info(f"[im-notify] resolve user={user_id} bot={app_id} ok")
    return BotContext(app_id=app_id, app_secret=secret, bot_type="chat_bot")

# Issue #3621：stage=created 挂单态的 owner_agent 哨兵——非真实流水线节点，
# 避免 UI/生命周期消费方把 "created" 误当归属节点展示（stage 与 owner 不复用同名值）。
_STAGE_CREATED_OWNER = "pending_trigger"

def persist_issue_no_dispatch(repo_key: str, issue_number, assignee: str = "",
                              title: str = "", description: str = "",
                              creator: str = "") -> None:
    """Issue #6715：上游建单号一落地就写 no-dispatch 标记，缩小回声抢先派发的窗口。

    卡片行尚未建档时先建最小行再写标记；后续 ensure_issue_task 幂等复用该行。
    最小行携带建单已知的 title/description/creator——复用分支不回填 description、
    created_by 仅在空值时补写，缺此三字段会使挂单卡片丢失描述并把创建人写成 assignee。
    失败仅告警——建档路径会再次写入，派发入口仍以标记读取结果为准。
    """
    from src.kernel.repo_key import to_repo_key, um_column_for_repo
    repo_key = to_repo_key(repo_key)
    _num = str(issue_number or "").lstrip("#").strip()
    if not _num:
        return

    def _mark() -> int:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("UPDATE issue SET no_dispatch=1 WHERE repo_key=? AND issue_number=?",
                      (repo_key, _num))
            _n = c.rowcount
            _rt_db.commit()
        return int(_n or 0)

    try:
        if _mark():
            return
        from src.domains.runtime.public import ensure_issue_card
        ensure_issue_card(repo_key, _num, assignee or "", um_column_for_repo(repo_key),
                          title=title, description=description, creator=creator)
        _mark()
    except Exception as _e:  # noqa: BLE001 - 标记早写失败由建档/派发路径兜底
        log.warning(f"persist no_dispatch failed for {repo_key}#{_num}: {_e}")


def is_issue_dispatch_suppressed(repo_key: str, issue_id) -> bool:
    """Issue #6715：读建单持久化的 no-dispatch 标记（issue_opened 派发前判定）。

    旧库缺列时按未抑制处理（False），不阻断派发——补列由注册式迁移收敛。
    """
    from src.kernel.repo_key import to_repo_key
    _num = str(issue_id or "").lstrip("#").strip()
    if not _num:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT no_dispatch FROM issue WHERE repo_key=? AND issue_number=? "
                      "ORDER BY id LIMIT 1", (to_repo_key(repo_key), _num))
            row = c.fetchone()
        return bool(row and int(row[0] or 0))
    except Exception as _e:
        log.debug(f"no_dispatch read skipped ({repo_key}#{_num}): {_e}")
        return False


class TaskCreateBody(BaseModel):
    repo_key: str = ""
    title: str = ""
    description: str = ""
    assignee: str = ""
    # Issue #7088: 企业空间优先级 ID（正整数）与 Issue 类型名；仅原生声明映射
    # 的平台（GitCode）接受，创建后由调用链回读确认已落地。
    priority: int | None = None
    issue_type: str = ""
    scene_id: str = ""
    # Issue #5455: opener-supplied scene name; when set it wins over the registry
    # name. Persisted in issue.carried_context (no schema change).
    scene_name: str = ""
    is_subtask_mode: int = 0
    # 内部字段：组织下派子任务的组织上下文快照引用（不参与普通建单）
    org_context_snapshot_id: str = ""
    # 组织下派策略：末尾 SRE/部署节点默认跳过（部署统一由组织级负责）
    skip_terminal_sre: bool = False
    # 仅在建单预检阶段容忍末尾 SRE 的问题，不写执行跳过标记（SRE 仍会执行）
    precheck_skip_terminal_sre: bool = False

    # Issue #3621：可选开关（默认 true 零破坏）。false = 只建单 + 同步平台 Issue，
    # 跳过流水线启动（stage=created 挂单，后续经 trigger_pending_issue_pipeline 首次触发入链）
    trigger_pipeline: bool = True

class TaskStatusBody(BaseModel):
    status: str = ""


class TaskConfirmBody(BaseModel):
    confirmation: str = "user_confirmed"

def get_issue_skip_terminal_sre(repo_key: str, issue_number) -> bool:
    """读取组织下派子单的末尾 SRE 跳过标记（runtime 库权威）。"""
    from src.kernel.issue_ident import native_issue_number
    _num = native_issue_number(issue_number)
    if not _num:
        return False
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT skip_terminal_sre FROM issue WHERE repo_key=? AND issue_number=?",
            (repo_key, _num),
        )
        row = c.fetchone()
    return bool(int(row[0] or 0)) if row else False


def set_issue_skip_terminal_sre(repo_key: str, issue_number, skip: bool = True) -> None:
    """写入组织下派子单的末尾 SRE 跳过标记（runtime 库权威）。"""
    from src.kernel.issue_ident import native_issue_number
    _num = native_issue_number(issue_number)
    if not _num:
        return
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE issue SET skip_terminal_sre=? WHERE repo_key=? AND issue_number=?",
            (1 if skip else 0, repo_key, _num),
        )
        _rt_db.commit()


def _cleanup_issue_attachments(repo_key: str, issue_number):
    """删除指定 issue 的所有附件（含用户手工上传）。**破坏性**：整目录清理，
    仅供明确丢弃场景使用；issue 关闭走 `_cleanup_auto_transferred_attachments`。"""
    try:
        from src.kernel.repo_key import split_owner_repo
        _owner, _rname = split_owner_repo(repo_key)
        _attach_cleanup_dir(_owner, _rname, str(issue_number))
    except Exception as _e:
        log.warning(f"Attachment cleanup failed: {_e}")

def confirm_issue_done(repo_key: str, issue_number: "int | str", confirmed_by: str = "issue_comment",
                       extra_statuses: tuple = (), skip_stage_if_no_change: bool = True,
                       completed_reason: "str | None" = None, stage_agent: str = "user"):
    """Issue 评论确认完成 → 关闭该 issue 所有 active 任务 + stage=done

    ``extra_statuses``：在主路径状态（active/processing）之外额外允许收敛的状态，
    供终态载体单处置复用（awaiting_input/pending_review）。
    ``skip_stage_if_no_change``：无真实状态变更时不推进 stage，避免落成
    「status=awaiting_input + stage=done」的不一致（Issue #2816 审查）。
    ``completed_reason``：结单原因；缺省沿用 ``confirmed_by``，供折叠终结等
    非人工路径写入自己的终态语义。
    ``stage_agent``：推进 stage 的 agent 名，沿用调用方身份而不固定写 ``user``。
    """
    statuses = ("active", "processing") + tuple(extra_statuses or ())
    reason = confirmed_by if completed_reason is None else completed_reason
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE issue SET status='completed', completed_reason=?, completed_at=datetime('now') "
            "WHERE repo_key=? AND issue_number=? AND status IN ("
            + ",".join("?" for _ in statuses) + ")",
            (reason, repo_key, issue_number, *statuses))
        affected = c.rowcount
        _rt_db.commit()
    if affected > 0 or not skip_stage_if_no_change:
        from src.api.session_store import set_issue_stage
        set_issue_stage(repo_key, f"#{issue_number}", "done", stage_agent)
    log.info(f"Issue #{issue_number} confirmed done by {confirmed_by} ({affected} tasks closed)")
    # done 通知已按用户裁定移除（2026-12-07）：结单回执不再发 IM 推送。
    # Issue #1748 补充：关闭后回收平台自动转存的评论媒体/编辑器图片（保留用户手工附件）
    _cleanup_auto_transferred_attachments(repo_key, issue_number)
    return affected

def mark_issue_manual_status(repo_key: str, issue_number: "int | str",
                              reason: str = "needs_human_terminal") -> str:
    """把 issue 置「等用户」人工态（status+stage）并返回当前状态（域内状态迁移单源）。

    Issue #2816：终态载体单被短路后由 a2a_terminal_guard 调用；状态/阶段取自
    ``pipeline_constants``（``PAUSED_ISSUE_STATUSES`` / ``MANUAL_ISSUE_STAGE``），
    避免 api 模块内再硬编码。Spec 要求「folded + 载体 terminal 的单据 stage 置人工态」，
    故 stage 同步写为 ``MANUAL_ISSUE_STAGE``；``patrol.issue_terminal`` 依据 status
    判定终态，不会因 stage 变更产生额外影响。
    可标记起始状态含 ``pending_review``（终态载体命中的在途审核态也要落人工态）；
    已处于暂停态时 UPDATE 不命中，但返回实际状态，供响应如实呈现。
    """
    from src.api.pipeline_constants import (
        MANUAL_ISSUE_STAGE, MARKABLE_PAUSE_STATUSES, PAUSED_ISSUE_STATUSES)
    from src.domains.runtime.vcs.api_client import _native_issue_number
    _paused = PAUSED_ISSUE_STATUSES[0]
    num = _native_issue_number(str(issue_number).lstrip("#"))
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE issue SET status=?, completed_reason=?, completed_at=NULL "
            "WHERE repo_key=? AND issue_number=? AND status IN ("
            + ",".join("?" for _ in MARKABLE_PAUSE_STATUSES) + ")",
            (_paused, reason, repo_key, num, *MARKABLE_PAUSE_STATUSES))
        _rt_db.commit()
        c.execute("SELECT status, stage, owner_agent FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (repo_key, num))
        row = c.fetchone()
    status = (row[0] or "") if row else ""
    if status == _paused:
        _owner = (row[2] or "") if row else ""
        try:
            from src.api.session_store import set_issue_stage
            set_issue_stage(repo_key, f"#{num}", MANUAL_ISSUE_STAGE, _owner)
        except Exception as _e:
            log.warning(f"mark_issue_manual_status: set stage failed "
                        f"{repo_key}/#{num}: {_e}")
        log.info(f"Issue #{issue_number} → {_paused}/{MANUAL_ISSUE_STAGE} ({reason})")
    return status


def resume_issue_from_manual(repo_key: str, issue_number: "int | str",
                             stage: str = "coding", owner_agent: str = "coding") -> bool:
    """把人工态/暂停态恢复为 processing 并推进 stage（幂等）。

    Issue #2816：``terminal_disposition.new_carrier`` / ``reassign`` 处置后调用。
    api 层不再直写 ``UPDATE issue``，状态集合单源于
    ``pipeline_constants.RESUMABLE_ISSUE_STATUSES``；状态迁移与
    ``_resume_issue_waiting`` 共用 ``_resume_issue_rows`` 单源。

    Issue #2816 复审（硬违规）：``UPDATE`` 未命中（``completed`` / ``cancelled`` 等
    已收敛单据、或并发改写）时**不得**再写 stage——否则 ``set_issue_stage`` 会把
    任务状态同步回 ``processing``，落成「status 终态 + stage=coding」并复活派发。
    """
    from src.api.pipeline_constants import RESUMABLE_ISSUE_STATUSES
    from src.domains.runtime.vcs.api_client import _native_issue_number
    num = _native_issue_number(str(issue_number).lstrip("#"))
    try:
        # 状态翻转与 stage 落点在同一事务内完成；已是 processing 的单（MySQL
        # rowcount=0）由 _resume_issue_rows 回读 status 视为幂等恢复。
        changed, _cur_stage, _ = _resume_issue_rows(
            repo_key, num, tuple(RESUMABLE_ISSUE_STATUSES),
            new_stage=stage, new_owner=owner_agent)
    except Exception as e:
        log.warning(f"resume_issue_from_manual: status update failed {repo_key}/#{num}: {e}")
        return False
    if not changed:
        log.info(f"Issue #{issue_number} not resumable (terminal or changed concurrently), "
                 f"stage untouched")
        return False
    try:
        # stage 已随状态事务提交；此处仅同步 task.status（幂等）。
        from src.api.session_store import set_issue_stage
        set_issue_stage(repo_key, f"#{num}", stage, owner_agent)
    except Exception as e:
        log.warning(f"resume_issue_from_manual: sync task status failed: {e}")
    log.info(f"Issue #{issue_number} resumed from manual → processing/{stage}")
    return True


def get_issue_lifecycle_status(repo_key: str, issue_number: "int | str") -> str:
    """读 Issue 当前 ``status``（只读；无记录/异常返回空串）。

    Issue #2816 复审：人工处置入口需在恢复前判状态上限——``completed`` /
    ``cancelled`` 等已收敛单据不得再被 ``new_carrier`` / ``reassign`` 拉回。
    """
    from src.domains.runtime.vcs.api_client import _native_issue_number
    num = _native_issue_number(str(issue_number).lstrip("#"))
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                      (repo_key, num))
            row = c.fetchone()
        return ((row[0] if row else "") or "").strip()
    except Exception as e:
        log.warning(f"get_issue_lifecycle_status failed {repo_key}/#{num}: {e}")
        return ""


def cancel_issue_task(repo_key: str, issue_number: int):
    """Issue 评论取消任务（Issue #1741：状态集合补齐 awaiting_input/pending_review，避免静默失效）"""
    with db_lock:
        c = _rt_db.cursor()
        affected = cancel_issue_rows(c, repo_key, issue_number)
        _rt_db.commit()
    log.info(f"Issue #{issue_number} cancelled ({affected} tasks)")
    # Issue #1748 补充：取消后同样回收自动转存媒体（保留用户手工附件）
    _cleanup_auto_transferred_attachments(repo_key, issue_number)
    return affected

def resume_issue_task(repo_key: str, issue_number: int):
    """会话内「恢复任务」状态收口（cancelled/failed → active）。

    Issue 评论 ``/resume`` 与卡片恢复按钮已改为共用 ``issue_resume_core``（置
    processing 并续派）；此处仅服务会话通道，不负责续派。
    """
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE issue SET status='active', completed_reason=NULL, completed_at=NULL "
            "WHERE repo_key=? AND issue_number=? AND status IN ('cancelled','failed')",
            (repo_key, issue_number))
        affected = c.rowcount
        _rt_db.commit()
    log.info(f"Issue #{issue_number} resumed ({affected} tasks)")
    return affected

class ProductionReleaseError(Exception):
    """发布校验链拒绝（detail 携带 code/message）。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

_PRODUCTION_RELEASE_APPROVAL_TTL = int(
    os.environ.get("PRODUCTION_RELEASE_APPROVAL_TTL") or 24 * 3600)

_FULL_SHA_RE = None  # lazy import re

def _is_full_sha(candidate_sha: str) -> bool:
    """候选提交须为完整 SHA（SHA-1=40 / SHA-256=64 位十六进制；短 SHA 不足以钉住候选版本）。"""
    global _FULL_SHA_RE
    if _FULL_SHA_RE is None:
        import re
        _FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
    return bool(_FULL_SHA_RE.match(candidate_sha or ""))

def _latest_sre_acceptance(repo_key: str, issue_number: int) -> dict | None:
    """取该需求最近一条已完成 sre 事件（验收证据锚点）。

    返回 {seq, payload}；无已完成 sre 事件返回 None（未验收）。
    """
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
                "AND agent_type='sre' AND status='completed' ORDER BY seq DESC LIMIT 1",
                (repo_key, f"#{issue_number}"))
            row = c.fetchone()
        if not row:
            return None
        try:
            payload = _json.loads(row[1] or "{}")
        except Exception:
            payload = {}
        return {"seq": row[0], "payload": payload if isinstance(payload, dict) else {}}
    except Exception as _e:
        log.warning(f"_latest_sre_acceptance failed: {_e}")
        return None

def issue_pending_release(repo_key: str, issue_number) -> bool:
    """Issue #6141：判定「PR 合入自动关单后，sre 发布任务是否仍待推进」。

    Spec 方案 A 的判定口径：**阶段未到 sre 且 Issue 未被标记为已发布**。
    - 阶段 ``sre`` / ``done`` → 已进入或完成发布，返回 False（幂等，不重复推进）；
    - 已有已完成 sre 事件（部署/验收落盘）或发布子单已回填 ``release_result``
      → 已被标记为已发布，返回 False；
    - ``cancelled`` / ``failed`` 终态 → 不放宽（非合入自动关单形态）；
    - 其余（含 close 侧先收口成的 ``pending_review`` 与 ``completed/issue_closed``）→ True。

    读失败一律 fail-closed（保守不推进）。
    """
    num = _native_issue_number(str(issue_number or "").lstrip("#"))
    if not num:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT status, completed_reason, stage, release_result "
                "FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, num))
            row = c.fetchone()
    except Exception as _e:  # noqa: BLE001 - 读失败保守不放宽
        log.warning(f"issue_pending_release read failed {repo_key}/#{issue_number}: {_e}")
        return False
    if not row:
        return False
    status = str(row[0] or "").strip().lower()
    stage = str(row[2] or "").strip().lower()
    release_result = str(row[3] or "").strip()
    if stage in ("sre", "done"):
        return False
    if status in ("cancelled", "canceled", "failed"):
        return False
    if release_result:
        return False
    if _latest_sre_acceptance(repo_key, num):
        return False
    return True


def is_release_subissue(repo_key: str, issue_number) -> bool:
    """判断 issue 是否为发布子单（release_target_env 非空即发布子单，普通 issue 恒 False）。

    PR #818 审查修复（Optional-3 回声竞态兜底）：
    - 兼容 "#N" 形态的 issue_id（webhook 回声 resolve_issue_id 返回带 # 前缀）；
    - 绑定字段落库前的竞态窗口内，标题前缀 `发布子单：` 作为兜底识别
      （该前缀为本入口专属命名，普通 issue 不会命中）。
    """
    try:
        _num = str(issue_number or "").lstrip("#").strip()
        # issue-ident（IK*）：双格式兼容——数字串→int，IK* 原样保留（勿 int() 强转）。
        from src.domains.runtime.vcs.api_client import _native_issue_number
        _num = _native_issue_number(_num)
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM issue WHERE repo_key=? AND issue_number=? "
                "AND (release_target_env != '' OR title LIKE '发布子单：%') LIMIT 1",
                (repo_key, _num))
            return c.fetchone() is not None
    except Exception:
        return False

def _release_subissue_title(issue_number: int, target_env: str, candidate_sha: str) -> str:
    """发布子单标题：`发布子单：需求 #{N} → {env} @ {sha12}`（平台 Issue 标题，可辨识）。"""
    _sha_short = (candidate_sha or "")[:12]
    _env = (target_env or "").strip()
    _title = f"发布子单：需求 #{issue_number} → {_env} @ {_sha_short}"
    return _title[:200]

def _release_subissue_body(repo_key: str, issue_number: int, candidate_sha: str,
                           target_env: str, evidence_ref: str,
                           approved_by: "str | int", approved_at: str) -> str:
    """发布子单 body：`## 父任务`（现有子任务识别机制）+ `## 发布绑定`（绑定要素落平台）。"""
    from src.kernel.repo_key import from_repo_key
    _repository = from_repo_key(repo_key) or repo_key.split(":", 1)[-1]
    _lines = [
        f"## 父任务",
        f"- 关联父任务：{_repository}#{issue_number}",
        "",
        "## 发布绑定",
        f"- 源需求：{issue_number}",
        f"- 候选提交：{candidate_sha}",
        f"- 目标环境：{target_env}",
        f"- 验收证据：{evidence_ref or '（见源需求 SRE 验收事件）'}",
        f"- 批准来源：user_id={approved_by or 0}（{approved_at or ''}）",
    ]
    return "\n".join(_lines)

def _sync_release_fields(repo_key: str, issue_number: "int | str", parent_issue_number: "int | str",
                         candidate_sha: str, target_env: str, evidence_ref: str,
                         approved_by: "str | int", approved_at: str) -> None:
    """将父任务关联（parent_issue_id/parent_issue_number/is_subtask_mode）+ 发布绑定要素
    写回发布子单 issue 行（创建时仅此一次；拒绝路径零写入）。"""
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE issue SET parent_issue_id=?, parent_issue_number=?, is_subtask_mode=1, "
            "release_candidate_sha=?, release_target_env=?, release_evidence_ref=?, "
            "release_approved_by=?, release_approved_at=?, updated_at=datetime('now') "
            "WHERE repo_key=? AND issue_number=?",
            (f"#{_native_issue_number(parent_issue_number)}", _native_issue_number(parent_issue_number),
             candidate_sha, target_env, evidence_ref or "", approved_by or 0,
             approved_at or "", repo_key, _native_issue_number(issue_number)))
        _rt_db.commit()

def create_release_subissue(repo_key: str, issue_number: "int | str", candidate_sha: str,
                            target_env: str, evidence_ref: str = "",
                            approved_by: "str | int" = "", approved_at: str = "",
                            api_token: str = "", dispatch: bool = True) -> dict:
    """为 done/completed 终态需求创建「发布子单」（方案 C：复用现有子任务机制）。

    校验链（按序，任一失败抛 ProductionReleaseError，**拒绝路径零写入**——
    不建平台 Issue、不动 issue 行、不增删 events，原验收证据天然保留）：
    1. 终态前置：源需求 issue.status 必须为 completed（非终态走正常流水线，拒绝）；
    2. SRE 验收前置：无已完成 sre 事件 → 拒绝（未验收不能发布）；
    3. 候选一致性：candidate_sha 须为完整 SHA（SHA-1=40 / SHA-256=64 位十六进制）且与
       sre 验收 payload 中的 candidate_sha（如有记录）一致；
    4. 目标环境：非空且 ≤64 字符；
    5. 批准时效：approved_at 距今 ≤ TTL（默认 24h）；
    6. 唯一性：同（源需求+候选SHA+目标环境）已存在发布子单（任意终态）→ 409 duplicate。

    成功路径：平台创建真实子任务 Issue（标题/body 含 `## 父任务` 链接，复用现有子任务
    识别机制）→ issue 行建档（is_subtask_mode=1 + parent_issue_id=源需求）+ release_*
    绑定字段 → stage=sre（直通 sre，不经 vod/issue/coding/qa）→ dispatch=True 时服务内
    直调 a2a_endpoint 派发 sre 执行部署。子单终态 release_result 即发布结果三分支。
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo, parse_repo_key
    repo_key = to_repo_key(repo_key)
    # PR #799 R1 语义保留：落库前统一小写——唯一绑定与验收记录对照口径一致，
    # 大小写变体不得绕过唯一性重复创建发布子单
    candidate_sha = (candidate_sha or "").strip().lower()
    target_env = (target_env or "").strip()
    evidence_ref = (evidence_ref or "").strip()

    # 1) 终态前置
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                  (repo_key, _native_issue_number(issue_number)))
        _row = c.fetchone()
    if not _row:
        raise ProductionReleaseError("issue_not_found", "需求不存在", status=404)
    if (_row[0] or "") != "completed":
        raise ProductionReleaseError(
            "not_terminal",
            f"需求当前状态为 {_row[0] or '(空)'}，非 completed 终态：生产续接仅适用于已完成需求"
            f"（进行中需求请走正常流水线，不使用发布入口）")

    # 2) SRE 验收前置
    _sre_ev = _latest_sre_acceptance(repo_key, issue_number)
    if not _sre_ev:
        raise ProductionReleaseError(
            "no_sre_acceptance",
            "该需求无已完成的 SRE 验收事件：缺少验收证据，拒绝创建发布子单")

    # 3) 候选一致性（格式 + 与验收记录对照）
    if not _is_full_sha(candidate_sha):
        raise ProductionReleaseError(
            "invalid_candidate_sha",
            "candidate_sha 必须为完整 SHA（40 位 SHA-1 或 64 位 SHA-256 十六进制；短 SHA 不足以钉住候选版本）")
    _accepted_sha = str(_sre_ev["payload"].get("candidate_sha") or "").strip()
    if _accepted_sha and _accepted_sha.lower() != candidate_sha.lower():
        raise ProductionReleaseError(
            "candidate_mismatch",
            f"候选提交与 SRE 验收记录不一致：验收记录 candidate_sha={_accepted_sha}，"
            f"请求 candidate_sha={candidate_sha}（候选变更拒绝发布）")

    # 4) 目标环境
    if not target_env or len(target_env) > 64:
        raise ProductionReleaseError(
            "invalid_target", "target_env 必填且不超过 64 字符（指定生产环境标识）")

    # 5) 批准时效
    from datetime import datetime, timezone as _tz
    _approved_at = (approved_at or "").strip()
    _parsed = None
    if _approved_at:
        try:
            _parsed = datetime.fromisoformat(_approved_at.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            _parsed = None
    if not _parsed:
        _parsed = datetime.now(_tz.utc)
        _approved_at = _parsed.isoformat()
    if _parsed.tzinfo is None:
        _parsed = _parsed.replace(tzinfo=_tz.utc)
    _age = (datetime.now(_tz.utc) - _parsed).total_seconds()
    if _age > _PRODUCTION_RELEASE_APPROVAL_TTL or _age < -_PRODUCTION_RELEASE_APPROVAL_TTL:
        raise ProductionReleaseError(
            "approval_expired",
            f"批准已过期：approved_at={_approved_at} 距今 {_age / 3600:.1f}h，"
            f"超过有效期 {_PRODUCTION_RELEASE_APPROVAL_TTL / 3600:.0f}h")

    # 6) 唯一性（显式查询前置；拒绝路径发生在平台建单之前——零外部写入）
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT id, issue_number, release_result FROM issue "
            "WHERE repo_key=? AND parent_issue_number=? AND release_target_env != '' "
            "AND release_candidate_sha=? AND release_target_env=? ORDER BY id DESC LIMIT 1",
            (repo_key, _native_issue_number(issue_number), candidate_sha, target_env))
        _dup = c.fetchone()
    if _dup:
        raise ProductionReleaseError(
            "duplicate",
            f"该绑定已存在发布子单（sub_issue_number={_dup[1]}，result={_dup[2] or '-'}）："
            f"同（需求+候选SHA+目标环境）禁止重复提交", status=409)

    # 平台建单：真实子任务 Issue（复用现有子任务机制——body 含 `## 父任务` 链接）
    _owner, _rname = split_owner_repo(repo_key)
    _provider, _, _ = parse_repo_key(repo_key)
    _title = _release_subissue_title(issue_number, target_env, candidate_sha)
    _body_txt = _release_subissue_body(repo_key, issue_number, candidate_sha,
                                       target_env, evidence_ref, approved_by, _approved_at)
    _sub_num = 0
    try:
        # D21/S32：统一命令层建 Issue（存量平台内部委托 _post_*，gitee 走卡路径）
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _client = VcsApiClient(_provider, api_token or "", _owner, _rname)
        _resp = _client.create_issue(_title, _body_txt, assignee="")
        if isinstance(_resp, dict):
            # issue-ident（IK*）：gitee 等平台返回字符串编号，int() 强转必炸——
            # 统一走 _native_issue_number（模块级已导入；数字串→int，IK* 原样保留）。
            _sub_num = _native_issue_number(_resp.get("number") or _resp.get("iid") or 0)
    except Exception as _e:
        raise ProductionReleaseError(
            "release_create_failed",
            f"创建发布子单 Issue 失败：{str(_e)[:200]}", status=502)
    if not _sub_num:
        raise ProductionReleaseError(
            "release_create_failed",
            "创建发布子单 Issue 失败（平台响应无 issue number）", status=502)
    # Issue #453 代发台账：建单入账（webhook 回声对账）
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        record_outbound(_provider, repo_key, "issue", str(_sub_num),
                        issue_number=str(_sub_num),
                        content_hash=content_hash_md5(_body_txt))
    except Exception as _le:
        log.warning(f"outbound_ledger record (release subissue) failed: {_le}")

    # issue 行建档（复用现有子任务机制：is_subtask_mode=1 + parent_issue_id=源需求）
    try:
        # 建档时即声明子任务模式（ensure_issue_task 写入 is_subtask_mode）
        _task_id = ensure_issue_task(
            repo_key, _sub_num, title=_title, description=_body_txt,
            assignee="", event_type="production_release",
            subtask_mode=1, owner_user_id=str(approved_by or ""))
    except Exception as _e:
        log.warning(f"release subissue ensure_issue_task failed: {_e}")
        raise ProductionReleaseError(
            "release_archive_failed", f"发布子单建档失败：{str(_e)[:200]}", status=500)
    if not _task_id:
        raise ProductionReleaseError("release_archive_failed", "发布子单建档失败", status=500)
    # 父任务关联 + 绑定要素落库（parent_issue_id/number + is_subtask_mode + release_* 一次写入）
    # PR #818 审查修复（R2 部分失败显式上报）：绑定/置阶段失败不再静默——
    # 子单缺 release 绑定会导致 webhook 回声进 vod 二次派发、回填钩子不识别、
    # 唯一性查询不计数；失败即抛 release_archive_failed（与建档失败路径一致）。
    # 唯一索引冲突（并发双提交绕过前置查询的兜底命中）映射 409 duplicate。
    try:
        _sync_release_fields(repo_key, _sub_num, _native_issue_number(issue_number), candidate_sha, target_env,
                             evidence_ref, approved_by, _approved_at)
    except Exception as _e:
        _err_txt = str(_e)
        if "unique" in _err_txt.lower() or "1062" in _err_txt:
            raise ProductionReleaseError(
                "duplicate",
                f"该绑定已存在发布子单（并发提交命中唯一约束，sub_issue_number={_sub_num}）",
                status=409)
        raise ProductionReleaseError(
            "release_archive_failed",
            f"发布子单绑定要素落库失败（sub_issue_number={_sub_num}，平台 Issue 已创建，"
            f"请人工核对）：{str(_e)[:200]}", status=500)
    # 直通 sre：设 stage=sre（跨过 vod/issue/coding/qa）
    try:
        from src.api.session_store import set_issue_stage
        set_issue_stage(repo_key, f"#{_sub_num}", "sre", "sre")
    except Exception as _e:
        raise ProductionReleaseError(
            "release_archive_failed",
            f"发布子单置 stage=sre 失败（sub_issue_number={_sub_num}，绑定要素已落库，"
            f"请人工核对阶段路由）：{str(_e)[:200]}", status=500)
    log.info(f"release subissue created: sub=#{_sub_num} parent=#{_native_issue_number(issue_number)} "
             f"repo={repo_key} sha={candidate_sha[:12]} env={target_env} approved_by={approved_by}")

    out = {"ok": True, "sub_issue_number": _sub_num, "issue_id": _task_id,
           "repo_key": repo_key, "parent_issue_number": _native_issue_number(issue_number),
           "candidate_sha": candidate_sha, "target_env": target_env,
           "evidence_ref": evidence_ref or "", "status": "sre", "seq": 0}

    if not dispatch:
        return out

    # 标准 A2A 派发 sre（服务内直调 a2a_endpoint，与 handoff_issue 同模式：
    # jwt 分支内部再校验 managed_repos，双保险；绑定上下文随 context/events.payload 持久化）
    _seq = _dispatch_release_sre(
        repo_key, _native_issue_number(issue_number), _sub_num, candidate_sha,
        target_env, evidence_ref or "", approved_by=approved_by or 0)
    if _seq:
        out["seq"] = _seq
    else:
        out["dispatch_error"] = "sre 派发未成功（事件未创建或被拦截），发布子单保留 stage=sre，可人工处理"
        log.warning(f"release subissue #{_sub_num}: sre dispatch returned no seq")
    return out

def _dispatch_release_sre(repo_key: str, issue_number: int, sub_issue_number: int,
                          candidate_sha: str, target_env: str, evidence_ref: str,
                          approved_by: "str | int" = "") -> int:
    """为发布子单派发携带发布上下文的 sre a2a_event，返回事件 seq（失败返回 0）。

    复用标准 /api/a2a 链路（鉴权、场景节点校验、去重、事件落库、引擎选择全保留）。
    事件挂子单 issue 时间线（issue_id=#{sub_issue_number}），payload 携带
    parent_issue/is_subtask_mode/context（不再需要旁路 production_release 锚点——
    回填按 task.issue_id 反查 issue 行即可）。
    """
    import json as _json
    from src.kernel.repo_key import from_repo_key
    from src.domains.runtime.routes.webhook import a2a_endpoint, A2AHandoffBody
    _repository = from_repo_key(repo_key) or repo_key.split(":", 1)[-1]
    _account = _repository.split("/", 1)[0] if "/" in _repository else ""
    _context = (f"发布子单 #{sub_issue_number}：源需求 #{issue_number} 已完成 SRE 验收并经用户批准"
                f"发布到指定环境。候选提交 {candidate_sha}，目标环境 {target_env}，"
                f"验收证据 {evidence_ref or '（见源需求 SRE 验收事件）'}。"
                f"请按生产发布流程执行部署，并在完成后回填实际部署结果"
                f"（部署成功/失败/未执行三分支）。")
    _a2a_body = A2AHandoffBody(agent="sre", payload={
        "repository": _repository,
        "account": _account,
        "issue_number": sub_issue_number,
        "pr_number": "",
        "context": _context,
        "is_subtask_mode": True,
        "parent_issue": f"#{_native_issue_number(issue_number)}",
    })
    _user = {"id": str(approved_by or ""), "username": "", "auth_type": "jwt"}
    # a2a_endpoint 为 async：创建端点为同步 def（线程池执行，无运行中 loop），直接
    # asyncio.run；若未来出现 async 调用方，用独立线程跑新 loop 兜底，避免嵌套 loop 报错。
    _res = None
    try:
        import asyncio as _aio2
        try:
            _loop = _aio2.get_running_loop()
        except RuntimeError:
            _loop = None
        if _loop and _loop.is_running():
            import concurrent.futures as _cf
            with _cf.ThreadPoolExecutor(max_workers=1) as _ex:
                _res = _ex.submit(lambda: _aio2.run(a2a_endpoint(None, _a2a_body, _user))).result(
                    timeout=60)
        else:
            _res = _aio2.run(a2a_endpoint(None, _a2a_body, _user))
    except Exception as _e:
        log.warning(f"_dispatch_release_sre failed: {_e}")
        return 0
    if isinstance(_res, dict):
        _seq = int(_res.get("seq") or 0)
        if _seq > 0:
            return _seq
    _body_txt = ""
    try:
        _raw = getattr(_res, "body", b"") or b""
        if isinstance(_raw, memoryview):
            _raw = _raw.tobytes()
        _parsed = _json.loads(bytes(_raw).decode("utf-8"))
        _body_txt = str(_parsed)
    except Exception:
        pass
    log.warning(f"_dispatch_release_sre: a2a returned no seq (res={_body_txt[:200] or _res})")
    return 0

def _has_deploy_url(result_text: str) -> bool:
    """从 sre 结果文本提取部署证据（与 _extract_deploy_url 同口径：artifacts/issue_summary 含 deploy_url）。"""
    import re as _re
    _txt = (result_text or "").strip()
    if not _txt:
        return False
    try:
        import json as _json
        _parsed = _json.loads(_txt)
        if isinstance(_parsed, dict):
            for _key in ("artifacts", "issue_summary"):
                _val = _parsed.get(_key)
                _cands = [str(x) for x in _val] if isinstance(_val, list) else (
                    [_val] if isinstance(_val, str) else [])
                if any(_re.search(r"deploy_url:\s*https?://\S+", _c) for _c in _cands):
                    return True
    except (ValueError, TypeError):
        pass
    return bool(_re.search(r"deploy_url:\s*https?://\S+", _txt))

def _backfill_release_subissue_result(repo_key: str, issue_number: int,
                                      exit_code: int, result_text: str = "") -> bool:
    """发布子单终态回填（结果三分支，幂等）。

    - exit_code != 0 → deploy_failed（release_failure_reason 取 result_text 摘要）；
    - exit_code == 0 且结构化产出携带 deploy_url 证据 → deployed_success；
    - exit_code == 0 但无部署证据 → not_executed（阶段 completed 不视为发布成功）。
    已回填（release_result 非空）不再覆盖；非发布子单（release_target_env 空）零影响。
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT release_target_env, release_result FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, _native_issue_number(issue_number)))
            row = c.fetchone()
        if not row or not (row[0] or ""):
            return False   # 非发布子单
        if row[1]:
            return True    # 幂等：已回填
    except Exception as _e:
        log.warning(f"_backfill_release_subissue_result lookup failed: {_e}")
        return False
    if exit_code != 0:
        _result = "deploy_failed"
        _reason = ((result_text or "").strip() or "sre 任务失败（exit_code != 0）")[:500]
    elif _has_deploy_url(result_text or ""):
        _result = "deployed_success"
        _reason = ""
    else:
        _result = "not_executed"
        _reason = ""
    # B1 SQL 双模式：'release_' || ? 的 || 拼接不被 mysql_compat 翻译层覆盖（仅
    # 'gitcode:' || col 一种模式），MySQL 后端会把 || 当逻辑或 → 写入 0。
    # 改为应用层拼接，双后端语义一致。
    _completed_reason = f"release_{_result}"
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET release_result=?, release_failure_reason=?, "
                "status='completed', completed_reason=?, "
                "stage='done', owner_agent='sre', completed_at=datetime('now'), "
                "updated_at=datetime('now') "
                "WHERE repo_key=? AND issue_number=? AND (release_result IS NULL OR release_result='')",
                (_result, _reason, _completed_reason, repo_key, _native_issue_number(issue_number)))
            _changed = c.rowcount > 0
            _rt_db.commit()
        if _changed:
            log.info(f"release subissue #{issue_number} backfilled: result={_result} "
                     f"repo={repo_key} exit={exit_code}")
        return _changed
    except Exception as _e:
        log.warning(f"_backfill_release_subissue_result write failed: {_e}")
        return False

# ===== Issue #3349：建单查重与上游超时策略 =====
# 背景：建单端点 `POST /api/issues/{owner}/{repo}` 是 async 路由，但查重曾逐页翻页
# （state=open&per_page=50，上限 1000 页）。open issue 越多查重越慢，单个建单请求在
# await 点之间独占事件循环，并发建单互相排队 → 超过网关 upstream timeout → 502。修法：
#   ① 查重改查平台库（本地 `issue` 台账，索引定位，成本与 open issue 数无关）；
#   ② 台账不可判定时才降级 VCS 探针，且**固定页数上限 + 显式单页超时**；
#   ③ 所有 VCS 出站一律 `asyncio.to_thread`，不允许在 async 路由内同步阻塞。
# Issue #3349 数值来源（B2 五源闸门，2026-11-24 架构守护条件 1 整改）：
# 本组常量的**可判定约束**（本项目已有记录）：
#   - CREATE_UPSTREAM_TIMEOUT 必须显著小于网关 upstream timeout：nginx
#     `proxy_read_timeout 300s`（deploy/nginx-grape.conf:156/176/211），25s 留 12 倍余量；
#   - 层级序 DEDUP(8) < HTTP(15) < UPSTREAM(25)：探针/单请求超时逐级放大，
#     保证查重探针先于建单 socket 超时、socket 超时先于请求级放弃，超时分层可判别；
#   - RECONCILE(5) + grace(5) < HTTP(15)：对账探针整体必须在建单 socket 超时内完成。
# 具体取值（8/15/25/5）的**上游延迟实测（建单/查重 P95/P99）尚未进行**，
# 已按「不成立则登记待决策」口径登记：docs/issue-3349/task.md「待决策数值」节，
# 实测后以 P99×3 为初值复核本组取值。
DEDUP_UPSTREAM_TIMEOUT = 8          # 查重探针单页超时（秒）；来源：层级序推导，待上游 P99 实测复核
DEDUP_FALLBACK_MAX_PAGES = 3       # 台账不可用时的降级扫描页数上限（成本有界：3×50=150 条）
DEDUP_FALLBACK_PAGE_SIZE = 50      # 与存量 GitCode 查重页大小一致（既有行为，spec §3）
CREATE_HTTP_TIMEOUT = 15           # 建单 POST socket 超时（秒）；来源：层级序推导，待上游 P99 实测复核
CREATE_UPSTREAM_TIMEOUT = 25       # 建单请求级放弃阈值（秒）；上界约束=网关 300s（nginx conf）
CREATE_RECONCILE_TIMEOUT = 5       # 建单超时后的对账探针超时（秒）；来源：层级序推导
RECONCILE_ABANDON_GRACE = 5         # 对账探针请求级放弃的额外宽限（秒）：wait_for 上限 = 探针超时 + 本宽限，
#                                   # 使 socket 超时先于放弃阈值触发、超时分支按探针失败而非放弃判别


def _dedup_repo_key(owner: str, repo: str, provider: str = "gitcode") -> str:
    """(owner, repo, provider) → 统一 repo_key（`provider:owner/repo`）。"""
    from src.kernel.repo_key import to_repo_key
    return to_repo_key(f"{owner}/{repo}", provider or "gitcode")


# Issue #5290：终态词表只在 pipeline_constants 定义，这里派生 SQL IN 子句，避免字面量漂移。
# （驱动任务终态在 Python 侧 `_dedup_issue_row_is_terminal` 判定，故无需 TASK 的 SQL IN 子句。）
_DEDUP_TERMINAL_ISSUE_SQL = ",".join(f"'{s}'" for s in DEDUP_TERMINAL_ISSUE_STATUSES)

# 「open」口径（Issue #5290）：issue.status 终态（completed/cancelled/failed）直接放行；
# 「驱动任务 latest 状态」在 Python 侧用 _dedup_issue_row_is_terminal 叠加判定——
# pipeline failed 不一定回写 issue.status，单看 issue.status 仍会误判在途并 409。
_OPEN_ISSUE_LEDGER_SQL = (
    "SELECT issue_number, status FROM issue "
    "WHERE repo_key=? AND {title_match} AND vcs_exists=1 "
    f"  AND COALESCE(status,'') NOT IN ({_DEDUP_TERMINAL_ISSUE_SQL}) "
    "ORDER BY id DESC LIMIT 1"
)


def _dedup_latest_task_status(cursor, repo_key: str, issue_number) -> str:
    """取该需求 latest 驱动任务状态（`#N` / `N` 两种 issue_id 写法都兼容）。"""
    variants = _issue_ident_variants(issue_number)
    if not variants:
        return ""
    ph = ",".join("?" for _ in variants)
    try:
        row = cursor.execute(
            f"SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id IN ({ph}) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, *variants)).fetchone()
    except Exception as e:  # noqa: BLE001 - 查不到任务按「非终态」保守处理
        log.warning(f"dedup latest task status query failed repo={repo_key} "
                    f"issue={issue_number}: {e}")
        return ""
    return str(row[0] or "").strip() if row else ""


def _dedup_issue_row_is_terminal(cursor, repo_key: str, issue_number,
                                 issue_status=None) -> bool:
    """终态判定单源（Issue #5290）：列表 + 驱动任务 latest 状态共用同一词表。

    ``issue_status`` 为调用方已知的 issue.status（台账行已查出时直接传入），
    缺省则回查台账。两条查重路径（台账 SQL / VCS 降级探针）都收敛到本函数，
    终态词表只引用 ``pipeline_constants.DEDUP_TERMINAL_*``。
    """
    if issue_status is None:
        row = cursor.execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=? "
            "ORDER BY id DESC LIMIT 1", (repo_key, issue_number)).fetchone()
        issue_status = row[0] if row else ""
    if str(issue_status or "").strip() in DEDUP_TERMINAL_ISSUE_STATUSES:
        return True
    return _dedup_latest_task_status(cursor, repo_key, issue_number) \
        in DEDUP_TERMINAL_TASK_STATUSES


def _dedup_vcs_hit_is_terminal(repo_key: str, issue_number) -> bool:
    """VCS 降级探针命中后，用与台账同一终态判定决定是否放行（Issue #5290）。

    上游 VCS 的 open 状态无法感知 pipeline failed（失败不关闭 Issue），因此命中
    同名 open Issue 后回查平台台账/驱动任务。**边界（best-effort）**：无台账行或
    查询异常时无法判终态 → 返回 False（保守保留命中，仍按重复建单拦截）——即
    「无台账仓库、上游 open 但流水线已终态」场景本次不予放行，需先由 webhook
    回流/建单建档补齐台账后才可判定；该边界已在 Spec 风险段认可。
    """
    try:
        with db_lock:
            # 三库模式：issue/agent_tasks 属 runtime 域，必须走域连接而非进程库（scan_pgconn 棘轮）。
            return _dedup_issue_row_is_terminal(_rt_db.cursor(), repo_key, issue_number)
    except Exception as e:  # noqa: BLE001 - 判定失败保守不放行
        log.warning(f"dedup VCS hit terminal check failed repo={repo_key} "
                    f"issue={issue_number}: {e}")
        return False


def _find_open_issue_by_title_ledger(owner: str, repo: str, title: str,
                                     provider: str = "gitcode") -> tuple[bool, int | None]:
    """平台库（本地 `issue` 台账）幂等查重 —— Issue #3349 主路径。

    台账行由两条链路写入：建单成功后的 `ensure_issue_task`、以及 webhook 回流建档，
    因此「同仓同名 open Issue」在平台侧有完整记录，无需向 VCS 翻页。

    查询分两步：① `repo_key + title` 精确命中（`idx_issue_repo_title` 索引定位，
    成本与仓内 issue 数无关）；② 未命中再退回同仓 `TRIM(title)` 比对（兼容历史行
    标题两端带空白，仓库级索引仍然生效）。

    Issue #5290：命中行若 issue.status 或驱动任务 latest 状态已终态，视为「可放行」，
    不再当作在途重复单（回归复跑无需改标题）。

    Returns:
        (authoritative, issue_number)：
        - ``(True, n)``   台账命中同名 open Issue → 直接复用该单号；
        - ``(True, None)``该仓库已有台账，确认无同名 open Issue（台账权威，无需打 VCS）；
        - ``(False, None)``该仓库无台账行或查询异常 → 调用方降级 VCS 探针。
    """
    repo_key = _dedup_repo_key(owner, repo, provider)
    norm_title = (title or "").strip()
    if not repo_key or not norm_title:
        return False, None
    try:
        with db_lock:
            # 三库模式：issue/agent_tasks 属 runtime 域，必须走域连接而非进程库（scan_pgconn 棘轮）。
            c = _rt_db.cursor()
            # 「open」口径：VCS 侧未确认删除，且 issue.status 不是终态
            # （completed/cancelled/failed 均放行；issue_closed 回流落在 completed 内，
            #  关闭后同名重开仍应放行，见 Issue #343/#3349/#5290 口径一致性）。
            row = c.execute(
                _OPEN_ISSUE_LEDGER_SQL.format(title_match="title=?"),
                (repo_key, norm_title)).fetchone()
            if not row:
                row = c.execute(
                    _OPEN_ISSUE_LEDGER_SQL.format(title_match="TRIM(title)=?"),
                    (repo_key, norm_title)).fetchone()
            if row and row[0]:
                # 叠加驱动任务 latest 状态：pipeline failed 时 issue.status 可能仍未终态。
                if not _dedup_issue_row_is_terminal(c, repo_key, row[0],
                                                    issue_status=row[1]):
                    return True, int(row[0])
            has_any = c.execute("SELECT 1 FROM issue WHERE repo_key=? LIMIT 1",
                                (repo_key,)).fetchone()
        return (bool(has_any), None)
    except Exception as e:
        log.warning(f"dedup ledger query failed (degrade to VCS probe): repo={repo_key}: {e}")
        return False, None


def _find_open_issue_by_title_vcs(api_token: str, owner: str, repo: str, title: str,
                                   provider: str = "gitcode",
                                   max_pages: int = DEDUP_FALLBACK_MAX_PAGES,
                                   timeout: int = DEDUP_UPSTREAM_TIMEOUT,
                                   exclude_number=None) -> int | None:
    """VCS 有界查重探针（平台库不可用时的降级路径，Issue #3349）。

    与存量全量翻页的差别：**不再翻到末页**——页数上限固定，单页显式超时，成本与
    open issue 总数解耦。策略本体仍在 VcsApiClient.find_open_issue_by_title
    （D36/S56 端口-适配器，GitHub 走 Search API 单请求精确匹配，其余平台按卡
    方言分页/状态取值），这里只承载 #3349 的有界参数。

    Issue #4450：`exclude_number` 透传给适配器（降级建单后的后台补查重钩子），
    用于查找「同名 open Issue 中 number != exclude_number 的另一单」。

    Issue #5290：命中上游 open Issue 后，若平台台账/驱动任务已终态（failed/
    cancelled/completed），按「终态放行」返回 None——与台账路径共用
    `_dedup_issue_row_is_terminal` 单源判定。**边界（best-effort）**：无台账行
    时无法判终态，保守返回命中单号（不放行），Spec 风险段已认可。

    Raises:
        RuntimeError: 查重失败（凭据失效/网络不可达/上游异常）——保持 Issue #343
            「查重失败不放行」语义，避免静默重复建单。
    """
    from src.domains.runtime.vcs.api_client import create_client
    _rk = f"{provider}:{owner}/{repo}"   # 恒带前缀：client 按 provider 选卡/策略
    _client = create_client(_rk, api_token)
    _num = _client.find_open_issue_by_title(title, max_pages=max(1, int(max_pages)),
                                            timeout=timeout,
                                            exclude_number=exclude_number)
    if _num is not None and _dedup_vcs_hit_is_terminal(_rk, _num):
        log.info(f"dedup VCS hit released as terminal: repo={_rk} issue={_num} "
                 f"title={str(title or '').strip()[:80]}")
        return None
    return _num


def _find_open_issue_by_title(api_token: str, owner: str, repo: str, title: str,
                             provider: str = "gitcode",
                             use_ledger: bool = True,
                             max_pages: int = DEDUP_FALLBACK_MAX_PAGES,
                             timeout: int = DEDUP_UPSTREAM_TIMEOUT) -> int | None:
    """幂等查找：同仓库已存在同名 open Issue → 返回其 number（避免重复建 issue）。

    D36/S56：策略下沉 VcsApiClient.find_open_issue_by_title（端口-适配器形态，
    调用方零平台分支）——github Search API vs 分页遍历、分页终止、
    {data:[]}/list 响应形态、token 失效抛 RuntimeError（#343/#344 契约）
    全部在适配器内部实现并由 S55/S56 用例锁死。
    Issue #3349：主路径改查平台库（本地 `issue` 台账，`(repo_key,title)` 索引
    定位），台账无法判定时才降级到**有界** VCS 探针（固定页数 + 显式单页超时，
    经适配器端口参数承载），使查重成本与 open issue 数解耦；调用方须用
    `asyncio.to_thread` 卸载，禁止在 async 路由内直接同步调用。

    返回 issue number（找到）或 None（真没找到）。token 失效时抛 RuntimeError。
    """
    if use_ledger:
        authoritative, num = _find_open_issue_by_title_ledger(owner, repo, title, provider=provider)
        if num is not None:
            return num
        if authoritative:
            return None
    return _find_open_issue_by_title_vcs(api_token, owner, repo, title,
                                          provider=provider, max_pages=max_pages,
                                          timeout=timeout)


# ===== Issue #4450：建单前置查重失败的语义分流 / 降级 / 后台补查重 =====
# 背景：查重异常只判 401，其余（403/429/超时/上游 5xx）一律折叠 502 并把上游
# 原文回吐给调用方——GitCode 的「凭据无权/非成员」恰好用 403 表达，最常见的
# 凭据失效永远进不了 401 分支；查重是读、建单是写，读失败即禁止写也无降级。
# 以下 helpers 与 create_task_via_issue / create_standard_task 两处共用同一口径。

# 429 响应头的重试提示（秒）：上游未给 Retry-After 时的兜底建议值
DEDUP_RATE_LIMIT_RETRY_AFTER = 30


def _dedup_upstream_status(exc: Exception) -> int:
    """查重异常 → 上游 HTTP 状态码（无码返回 0）。

    复用 token_error.extract_http_status_from_exc（`(NNN)` 括号形态，#343 契约，
    api_client._dedup_error_text 保证错误文本携带该形态），再按 `HTTP NNN` 形态
    兜底——对齐 `_vcs_error_map.upstream_status_code` 的双正则口径，但不直接
    import mgmt 路由模块（runtime 域跨域走 mgmt.public 公共面，避免分层违规）。
    """
    from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
    _code = extract_http_status_from_exc(exc)
    if _code:
        return int(_code)
    import re as _re
    _m = _re.search(r"HTTP (\d{3})", str(exc))
    return int(_m.group(1)) if _m else 0


def _dedup_is_degradable(upstream_code: int) -> bool:
    """无码（超时/网络）或上游 5xx → 可降级建单（Issue #4450 Spec-3）。

    这些失败不指向「凭据/权限/参数」等确定性错误，重试也无解；查重是读、
    建单是写，读路径抖动不应硬阻断写入口——降级建单（dedup_skipped=true）
    + 后台补查重兜底重复风险。
    """
    return upstream_code == 0 or 500 <= upstream_code < 600


def _dedup_skip_reason_for(upstream_code: int) -> str:
    """降级原因（响应 dedup_skip_reason 字段 + 日志）：upstream_unavailable / upstream_5xx。"""
    return "upstream_5xx" if 500 <= int(upstream_code or 0) < 600 else "upstream_unavailable"


# Issue #4450：查重失败的确定性错误（非降级类）→ 语义化 HTTPException 的单点构造，
# 主分流分支与退避重试失败共用同一口径（防两处 detail 漂移）。
def _dedup_hard_error_for(upstream_code: int, *, using_user_token: bool,
                          trace_id: str, idempotency_key: str,
                          provider: str = "") -> HTTPException:
    """401/403/429/404/其它 4xx → 对应语义错误；调用方 `raise` 即可。

    用户 token 401 在此不走刷新链（本 helper 只服务「退避重试后仍失败」的兜底——
    已失败两次，直接给重新登录引导），首次用户 401 的刷新重试在主分支内联维护。
    """
    from src.domains.runtime.vcs.token_error import (BOT_TOKEN_INVALID_MSG,
                                                     GITCODE_USER_TOKEN_INVALID_MSG)
    if upstream_code == 401:
        if using_user_token:
            # 评审 B-1：401 重授权出口必须带 provider 并按平台给文案，
            # 否则前端把未知平台归一为 gitcode（GitHub 用户被导向 GitCode 授权页）。
            from src.api.oauth_token import reauth_required_detail
            from src.domains.runtime.vcs.token_error import user_token_invalid_msg
            _detail = reauth_required_detail(provider)
            _detail["message"] = f"查重失败，{user_token_invalid_msg(provider)}"
            _detail["trace_id"] = trace_id
            _detail["idempotency_key"] = idempotency_key
            return HTTPException(status_code=401, detail=_detail)
        return HTTPException(status_code=401, detail={
            "code": 401,
            "error_code": "TOKEN_REJECTED_UPSTREAM",
            "message": f"查重失败，{BOT_TOKEN_INVALID_MSG}",
            "trace_id": trace_id,
            "idempotency_key": idempotency_key})
    if upstream_code == 403:
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
            "message": "查重失败：Token 权限不足或非成员（上游 403），"
                       "请检查仓库凭据权限或改用有权限的 Token 后重试",
            "trace_id": trace_id,
            "idempotency_key": idempotency_key})
    if upstream_code == 429:
        return HTTPException(
            status_code=429,
            detail={"code": 429,
                    "error_code": "UPSTREAM_RATE_LIMITED",
                    "message": "查重失败：上游限流（429），请稍后重试",
                    "retryable": True,
                    "trace_id": trace_id,
                    "idempotency_key": idempotency_key},
            headers={"Retry-After": str(DEDUP_RATE_LIMIT_RETRY_AFTER)})
    if upstream_code == 404:
        return HTTPException(status_code=404, detail={
            "code": 404,
            "message": "查重失败：仓库不存在或无权访问（上游 404）",
            "trace_id": trace_id,
            "idempotency_key": idempotency_key})
    # 其它 4xx：不猜归因，保留 502 网关语义，但不回吐上游原文（#4450 防泄露）
    return HTTPException(status_code=502, detail={
        "code": 502,
        "message": f"查重失败：上游返回异常（HTTP {upstream_code}），请稍后重试",
        "trace_id": trace_id,
        "idempotency_key": idempotency_key})


def _dedup_retry_backoff_sec() -> float:
    """降级前的退避重试间隔（秒）；env DEDUP_RETRY_BACKOFF_SEC，非法/负数回退 1.0。

    ≤0 表示关闭重试、探针失败即降级（上游已确认瘫了时省一次无谓等待）。
    """
    try:
        _v = float(os.environ.get("DEDUP_RETRY_BACKOFF_SEC", "1.0"))
    except (TypeError, ValueError):
        return 1.0
    return _v if _v > 0 else 0.0


def _dedup_recheck_delay_sec() -> float:
    """降级建单后的后台补查重延迟（秒）；env DEDUP_RECHECK_DELAY_SEC，缺省 30。

    给上游恢复 + webhook 回流留窗口，避免补查重撞上同一波抖动。
    """
    try:
        _v = float(os.environ.get("DEDUP_RECHECK_DELAY_SEC", "30"))
    except (TypeError, ValueError):
        return 30.0
    return _v if _v >= 0 else 30.0


def _observe_dedup_fail(upstream_code: int) -> str:
    """建单查重失败计数（grape_issue_create_dedup_failed_total{code}，Issue #4450 Spec-4）。

    收集器未安装（worker 包无 prometheus_client）/导入失败时 no-op，
    不影响建单主流程；返回归一后的 code 标签供测试断言。
    """
    try:
        from src.kernel.issue_create_metrics import observe_dedup_failed
        return observe_dedup_failed(upstream_code)
    except Exception:  # pragma: no cover - 指标是旁路，绝不阻断建单
        return ""


def _close_duplicate_issue_and_linkback(api_token: str, provider: str, owner: str,
                                         repo: str, dup_num, orig_num,
                                         title: str, trace_id: str = "") -> dict:
    """补查重确认重复 → 自动关闭新建单并在其上回链原单（同步核心，线程卸载执行）。

    关单与回链各自独立容错：关单失败时仍尝试回链（至少留痕指路），
    两者结果都带回给调用方记日志。响应/评论文案不含上游原文与内部 URL。
    """
    from src.domains.runtime.vcs.api_client import VcsApiClient
    _client = VcsApiClient(provider, api_token, owner, repo)
    out = {"closed": False, "commented": False}
    try:
        _close = _client.close_issue(dup_num)
        out["closed"] = bool(isinstance(_close, dict) and "error" not in _close)
    except Exception as _e:
        log.warning(f"dedup recheck: close duplicate issue #{dup_num} failed: {_e}")
    try:
        _body = (f"重复建单自动关闭：查重降级建单后的后台补查重确认，本单与已存在的 "
                 f"Issue #{orig_num}（{title.strip()[:80]}）标题重复。"
                 f"请前往原单 #{orig_num} 继续跟进，本单将被关闭。"
                 + (f"（trace_id: {trace_id}）" if trace_id else ""))
        _cm = _client.post_issue_comment(dup_num, _body)
        out["commented"] = bool(isinstance(_cm, dict) and "error" not in _cm)
    except Exception as _e:
        log.warning(f"dedup recheck: linkback comment on #{dup_num} failed: {_e}")
    return out


def _post_create_dedup_recheck_once(api_token: str, provider: str, owner: str,
                                     repo: str, title: str, created_num,
                                     trace_id: str = "") -> dict:
    """降级建单后的补查重（同步核心，调用方须卸载到工作线程执行，Issue #4450 Spec-3）。

    探测「同名 open Issue 中 number != 本次新建号」的另一单（台账与标题缓存
    都已被新建单污染/遮蔽，必须走 exclude VCS 探针）：
    - 探测失败：status=recheck_failed（不重试，后续 webhook/人工建单重试兜底）；
    - 未命中：status=no_duplicate（降级未引入重复，无动作）；
    - 命中：status=duplicate_closed → 自动关单 + 回链原单。
    """
    try:
        _other = _find_open_issue_by_title_vcs(api_token, owner, repo, title,
                                               provider=provider,
                                               exclude_number=created_num)
    except RuntimeError as _e:
        _code = _dedup_upstream_status(_e)
        _observe_dedup_fail(_code)
        log.warning(f"create_task: dedup recheck failed (repo={owner}/{repo}, "
                    f"upstream_status={_code or 'nocode'}): {_e}")
        return {"status": "recheck_failed", "created_number": created_num}
    if _other is None:
        log.info(f"create_task: dedup recheck found no duplicate (repo={owner}/{repo} "
                 f"issue=#{created_num}) — degraded create stands")
        return {"status": "no_duplicate", "created_number": created_num}
    _act = _close_duplicate_issue_and_linkback(api_token, provider, owner, repo,
                                               created_num, _other, title,
                                               trace_id=trace_id)
    log.warning(f"create_task: dedup recheck confirmed duplicate — auto-closed #{created_num} "
                f"(linkback to #{_other}, closed={_act['closed']}, commented={_act['commented']}) "
                f"repo={owner}/{repo}")
    return {"status": "duplicate_closed", "created_number": created_num,
            "original_number": _other, **_act}


async def _post_create_dedup_recheck(api_token: str, provider: str, owner: str,
                                      rname: str, title: str, created_num,
                                      trace_id: str = "", delay: float | None = None) -> dict:
    """async 路径补查重包装：延迟 → 线程卸载执行同步核心（#3349 卸载纪律）。"""
    _delay = _dedup_recheck_delay_sec() if delay is None else float(delay)
    if _delay > 0:
        await asyncio.sleep(_delay)
    return await asyncio.to_thread(
        _post_create_dedup_recheck_once, api_token, provider, owner, rname,
        title, created_num, trace_id)


# 与 _knowledge_warm_tasks 同款任务集合：持有引用防 GC，完成即摘除
_dedup_recheck_tasks: set = set()


def _schedule_post_create_dedup_recheck(api_token: str, provider: str, owner: str,
                                        rname: str, title: str, created_num,
                                        trace_id: str = "") -> None:
    """调度后台补查重（async 上下文，create_task_via_issue 降级建单后调用）。

    调度失败（无事件循环等）只告警不抛——补查重是兜底保障，
    不能反过来阻断已成功的建单响应。
    """
    try:
        _t = asyncio.ensure_future(_post_create_dedup_recheck(
            api_token, provider, owner, rname, title, created_num, trace_id=trace_id))
        _dedup_recheck_tasks.add(_t)
        _t.add_done_callback(_dedup_recheck_tasks.discard)
    except Exception as _e:  # pragma: no cover - 调度兜底
        log.warning(f"create_task: schedule dedup recheck failed (repo={owner}/{rname}): {_e}")


def _post_create_dedup_recheck_sync(api_token: str, provider: str, owner: str,
                                    rname: str, title: str, created_num,
                                    trace_id: str = "", delay: float | None = None) -> dict:
    """同步路径补查重包装（onboarding create_standard_task 等无事件循环上下文）。"""
    import time as _time
    _delay = _dedup_recheck_delay_sec() if delay is None else float(delay)
    if _delay > 0:
        _time.sleep(_delay)
    return _post_create_dedup_recheck_once(api_token, provider, owner, rname,
                                           title, created_num, trace_id)


def _schedule_post_create_dedup_recheck_thread(api_token: str, provider: str, owner: str,
                                               rname: str, title: str, created_num,
                                               trace_id: str = "") -> None:
    """调度后台补查重（同步上下文，守护线程；与 async 版同一核心/同一延迟口径）。"""
    try:
        import threading as _threading
        _t = _threading.Thread(
            target=_post_create_dedup_recheck_sync,
            args=(api_token, provider, owner, rname, title, created_num),
            kwargs={"trace_id": trace_id},
            daemon=True,
            name=f"dedup-recheck-{owner}-{rname}-{created_num}")
        _t.start()
    except Exception as _e:  # pragma: no cover - 调度兜底
        log.warning(f"create_standard_task: schedule dedup recheck failed "
                    f"(repo={owner}/{rname}): {_e}")


# ===== Issue #6336（reland #3561）：建单平台先落库 + 预分配 issue_number + 外部异步补挂 =====
# 请求周期只做本地可完成的工作（本地查重/场景预校验/预分配号/落 issue_external_sync 行），
# 权威建单与卡键迁移由后台 worker 按状态机 pending→syncing→synced/failed 推进。
# 补挂失败不阻断建单：状态披露 + 15/30/60s 指数退避（上限 1h）+ retry_failed_issue_sync 补偿。
_ISSUE_EXTERNAL_SYNC_TABLE = "grape_t_issue_external_sync"
_ISSUE_EXTERNAL_SYNC_TASKS: set = set()
_issue_external_sync_table_ready = False


def _external_sync_enabled() -> bool:
    """异步补挂开关（默认开启）。``ISSUE_EXTERNAL_SYNC=0`` 回到旧同步链。"""
    return str(os.environ.get("ISSUE_EXTERNAL_SYNC", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _external_sync_autorun() -> bool:
    """是否允许后台自动起巡检（测试默认不自起，由用例显式调 tick）。"""
    if os.environ.get("ISSUE_EXTERNAL_SYNC_AUTORUN") is not None:
        return str(os.environ.get("ISSUE_EXTERNAL_SYNC_AUTORUN")).strip().lower() not in (
            "0", "false", "off", "no")
    return not os.environ.get("PYTEST_CURRENT_TEST")


def _ensure_external_sync_table() -> None:
    """幂等建表（迁移已登记；此处兜底直连，保证降级建单首次即可落行）。"""
    global _issue_external_sync_table_ready
    if _issue_external_sync_table_ready:
        return
    from src.domains.runtime.migrations.issue_external_sync import (
        ensure_issue_external_sync_table,
    )
    ensure_issue_external_sync_table()
    _issue_external_sync_table_ready = True


def _external_sync_backoff_sec(attempts: int) -> float:
    """补挂失败退避：15/30/60s 起，逐次翻倍，上限 1h。"""
    _override = os.environ.get("ISSUE_EXTERNAL_SYNC_BACKOFF_SEC")
    if _override is not None:
        try:
            return max(0.0, float(_override))
        except (TypeError, ValueError):
            pass
    _a = max(1, int(attempts or 1))
    return float(min(3600, 15 * (2 ** (_a - 1))))


def _external_sync_now() -> float:
    import time as _t
    return _t.time()


def _external_sync_stamp(now: float | None = None) -> str:
    from datetime import datetime as _dt, timezone as _tz
    _now = _external_sync_now() if now is None else now
    return _dt.fromtimestamp(_now, _tz.utc).isoformat()


def _allocate_preassigned_issue_number(repo_key: str) -> int:
    """本地预分配 issue_number：取 issue 台账与本表已预分配号的最大值 +1。"""
    _ensure_external_sync_table()
    with db_lock:
        c = _rt_db.cursor()
        _max = 0
        try:
            c.execute("SELECT issue_number FROM issue WHERE repo_key=?", (repo_key,))
            while True:
                _row = c.fetchone()
                if not _row:
                    break
                try:
                    _max = max(_max, int(str(_row[0]).lstrip("#")))
                except (TypeError, ValueError):
                    continue
        except Exception:  # pragma: no cover - 台账不可用按预分配表兜底
            pass
        try:
            c.execute(
                f"SELECT MAX(preassigned_number) FROM {_ISSUE_EXTERNAL_SYNC_TABLE} "
                "WHERE repo_key=?", (repo_key,))
            _r = c.fetchone()
            if _r and _r[0]:
                _max = max(_max, int(_r[0]))
        except Exception:  # pragma: no cover
            pass
    return _max + 1


def _insert_external_sync_row(*, repo_key: str, owner: str, repo: str, provider: str,
                              preassigned_number: int, title: str, body_text: str,
                              assignee: str, creator: str, scene_id: str,
                              scene_name: str, trigger_pipeline: bool = True) -> str:
    """落 pending 补挂行，返回补挂 id（请求周期唯一本地副作用）。"""
    _ensure_external_sync_table()
    import uuid as _uuid
    _id = f"iesy_{_uuid.uuid4().hex[:20]}"
    _now = _external_sync_now()
    with db_lock:
        c = _rt_db.cursor()
        _issue_repo.insert_external_sync_row(
            c, _ISSUE_EXTERNAL_SYNC_TABLE,
            row_id=_id, repo_key=repo_key, owner=owner, repo=repo, provider=provider,
            preassigned_number=preassigned_number, issue_number="",
            title=title, body=body_text, assignee=assignee, creator=creator,
            scene_id=scene_id, scene_name=scene_name,
            trigger_pipeline=trigger_pipeline,
            created_at=_external_sync_stamp(_now), updated_at=_external_sync_stamp(_now))
        _rt_db.commit()
    return _id


def _claim_external_sync_rows(limit: int = 10, now: float | None = None) -> list[dict]:
    """原子认领到期补挂行（pending/failed 且 next_retry_at 已到）→ syncing。"""
    _ensure_external_sync_table()
    _now = _external_sync_now() if now is None else now
    _claimed: list[dict] = []
    with db_lock:
        c = _rt_db.cursor()
        _cols, _rows = _issue_repo.select_claimable_external_sync_rows(
            c, _ISSUE_EXTERNAL_SYNC_TABLE, _now, limit)
        for _r in _rows:
            _row = dict(zip(_cols, _r))
            if _issue_repo.mark_external_sync_syncing(
                    c, _ISSUE_EXTERNAL_SYNC_TABLE,
                    _external_sync_stamp(_now), _row["id"]):
                _row["status"] = "syncing"
                _claimed.append(_row)
        _rt_db.commit()
    return _claimed


def _fail_external_sync_row(row: dict, last_error: str, now: float | None = None) -> None:
    """补挂失败：status=failed + attempts+1 + 指数退避 next_retry_at（不阻断建单）。"""
    _now = _external_sync_now() if now is None else now
    _attempts = int(row.get("attempts") or 0) + 1
    _next = _now + _external_sync_backoff_sec(_attempts)
    with db_lock:
        c = _rt_db.cursor()
        _issue_repo.mark_external_sync_failed(
            c, _ISSUE_EXTERNAL_SYNC_TABLE,
            _attempts, _next, str(last_error)[:500],
            _external_sync_stamp(_now), row["id"])
        _rt_db.commit()
    log.warning(f"issue_external_sync: row {row['id']} failed (attempts={_attempts}, "
                f"retry_in={int(_next - _now)}s): {str(last_error)[:160]}")


def _resolve_external_sync_token(repo_key: str) -> str:
    """后台补挂取凭据（不落库、不落日志；token 不入 issue_external_sync 行）。"""
    try:
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        _cred = resolve_credential_detailed(repo_key, probe=False)
        if _cred and _cred.ok and _cred.token:
            return _cred.token
    except Exception as _e:  # pragma: no cover - 凭据解析失败走降级
        log.debug(f"issue_external_sync: credential resolve failed: {_e}")
    return ""


def _finish_external_sync_row(row: dict, actual_number, now: float | None = None) -> None:
    """补挂成功：迁移卡键（preassigned→actual）+ 建档 + 场景/流水线收尾。"""
    from src.domains.runtime.vcs.api_client import _native_issue_number as _nnum
    _actual = _nnum(actual_number)
    _now = _external_sync_now() if now is None else now
    _repo_key = row["repo_key"]
    # Issue #6715：补挂行携带建单派发意图；false → 建档写 no_dispatch=1、保持 stage=created、
    # 跳过 run_pipeline，与请求周期建单的「不派发」语义一致。旧行缺列按派发处理。
    _no_dispatch = not bool(int(row.get("trigger_pipeline", 1)))
    with db_lock:
        c = _rt_db.cursor()
        _issue_repo.mark_external_sync_synced(
            c, _ISSUE_EXTERNAL_SYNC_TABLE,
            str(_actual), _external_sync_stamp(_now), row["id"])
        _rt_db.commit()
    # 本地卡键迁移：新建单号建档（幂等）
    try:
        ensure_issue_task(
            _repo_key, _actual, row.get("title") or "", row.get("body") or "",
            assignee=row.get("assignee") or "",
            creator=row.get("creator") or "",
            no_dispatch=_no_dispatch)
    except Exception as _e:
        log.warning(f"issue_external_sync: ensure_issue_task failed #{_actual}: {_e}")
    try:
        from src.domains.runtime.vcs.api_client import remember_open_issue_title
        remember_open_issue_title(
            row.get("provider") or "gitcode", row.get("owner") or "",
            row.get("repo") or "", row.get("title") or "", _actual)
    except Exception:
        pass
    _scene = (row.get("scene_id") or "").strip()
    if _scene:
        try:
            from src.api.session_store import set_issue_scene
            set_issue_scene(_repo_key, f"#{_actual}", _scene)
        except Exception as _e:
            log.warning(f"issue_external_sync: set_issue_scene failed #{_actual}: {_e}")
    if _no_dispatch:
        # 建档默认落 vod，挂单必须显式钉在 created，等价于请求周期 trigger_pipeline=false。
        try:
            from src.api.session_store import set_issue_stage
            set_issue_stage(_repo_key, f"#{_actual}", "created", _STAGE_CREATED_OWNER,
                            assignee=row.get("assignee") or "")
        except Exception as _e:
            log.debug(f"issue_external_sync: set created stage failed #{_actual}: {_e}")
        log.info(f"issue_external_sync: synced #{row.get('preassigned_number')} -> #{_actual} "
                 f"repo={_repo_key} (trigger_pipeline=false, held at created)")
        return
    try:
        from src.api.session_store import set_issue_stage
        set_issue_stage(_repo_key, f"#{_actual}", "vod", "vod",
                        assignee=row.get("assignee") or "")
    except Exception as _e:
        log.debug(f"issue_external_sync: set_issue_stage failed #{_actual}: {_e}")
    # 流水线触发（best-effort，失败不阻断补挂成功）
    try:
        import json as _json
        _assign = row.get("creator") or ""
        _payload, _headers = _internal_issue_trigger_contract(
            row.get("provider") or "gitcode", row.get("owner") or "",
            row.get("repo") or "", _actual, row.get("title") or "", _assign)
        _payload["_grape_internal_trigger"] = True
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline
        run_pipeline(_json.dumps(_payload).encode(), _headers,
                     account=_repo_key, repo_key_override=_repo_key)
    except Exception as _e:
        log.warning(f"issue_external_sync: pipeline trigger failed #{_actual}: {_e}")
    log.info(f"issue_external_sync: synced #{row.get('preassigned_number')} -> #{_actual} "
             f"repo={_repo_key}")


def _sync_external_sync_row(row: dict) -> None:
    """单行补挂：权威查重 → 成员预校验 → 建单 → 卡键迁移/finalize。"""
    _provider = row.get("provider") or "gitcode"
    _owner = row.get("owner") or ""
    _repo = row.get("repo") or ""
    _title = row.get("title") or ""
    _token = _resolve_external_sync_token(row["repo_key"])
    if not _token:
        _fail_external_sync_row(row, "credential_missing")
        return
    _assignee = row.get("assignee") or ""
    if _assignee:
        # Issue #5993：平台差异走能力位，不写 provider 白名单；不具备成员预检的平台跳过。
        from src.domains.mgmt.vcs import capabilities as _vcs_caps
        if _vcs_caps.can_check_assignee_member(_provider):
            try:
                _state = _gitcode_assignee_member_check(_token, _owner, _repo, _assignee)
                if _state == "not_member":
                    log.warning(f"issue_external_sync: assignee {_assignee} not member, "
                                f"drop assignee on #{row.get('preassigned_number')}")
                    _assignee = ""
            except Exception as _e:
                log.debug(f"issue_external_sync: member precheck failed: {_e}")
    try:
        _existing = _find_open_issue_by_title(
            _token, _owner, _repo, _title, provider=_provider)
    except Exception as _e:
        _fail_external_sync_row(row, f"dedup_failed: {str(_e)[:200]}")
        return
    try:
        if _existing is not None:
            _actual = _existing
        else:
            _resp = _create_issue_unified(
                _token, _provider, _owner, _repo, _title,
                row.get("body") or "", assignee=_assignee)
            if not isinstance(_resp, dict):
                raise RuntimeError(f"create returned non-dict: {str(_resp)[:200]}")
            _actual = _resp.get("number") or _resp.get("iid") or _resp.get("id")
            if _actual in (None, ""):
                raise RuntimeError(f"create returned no issue number: {str(_resp)[:200]}")
    except Exception as _e:
        _fail_external_sync_row(row, f"create_failed: {str(_e)[:200]}")
        return
    _finish_external_sync_row(row, _actual)


def run_external_sync_tick(limit: int = 10, now: float | None = None) -> int:
    """巡检一轮：认领到期行并逐行补挂，返回本轮处理行数（2s 巡检 worker 的核心）。"""
    _rows = _claim_external_sync_rows(limit=limit, now=now)
    for _r in _rows:
        try:
            _sync_external_sync_row(_r)
        except Exception as _e:  # pragma: no cover - 单行异常不拖垮整轮
            log.warning(f"issue_external_sync: tick row {_r.get('id')} crashed: {_e}")
            try:
                _fail_external_sync_row(_r, f"tick_crashed: {str(_e)[:200]}")
            except Exception:
                pass
    return len(_rows)


def retry_failed_issue_sync(now: float | None = None) -> int:
    """补偿重挂：把 failed 行立即置为到期，返回置位行数。"""
    _ensure_external_sync_table()
    _now = _external_sync_now() if now is None else now
    with db_lock:
        c = _rt_db.cursor()
        _n = _issue_repo.reset_failed_external_sync(
            c, _ISSUE_EXTERNAL_SYNC_TABLE, _external_sync_stamp(_now))
        _rt_db.commit()
    return int(_n)


def _schedule_external_sync_tick(delay: float = 2.0) -> None:
    """调度一次后台巡检（2s 巡检；测试默认不自起，由用例显式调 tick）。"""
    if not _external_sync_autorun():
        return
    try:
        async def _run_tick():
            await asyncio.sleep(max(0.0, float(delay)))
            await asyncio.to_thread(run_external_sync_tick)
        _t = asyncio.ensure_future(_run_tick())
        _ISSUE_EXTERNAL_SYNC_TASKS.add(_t)
        _t.add_done_callback(_ISSUE_EXTERNAL_SYNC_TASKS.discard)
    except Exception as _e:  # pragma: no cover - 调度兜底
        log.warning(f"issue_external_sync: schedule tick failed: {_e}")


def get_external_sync_status(repo_key: str, issue_number) -> dict | None:
    """读补挂状态（issues detail 透出用）：按预分配号或实际号命中最新一行。"""
    try:
        _ensure_external_sync_table()
        _num = str(issue_number).lstrip("#").strip()
        if not _num:
            return None
        with db_lock:
            c = _rt_db.cursor()
            _r = _issue_repo.select_external_sync_status(
                c, _ISSUE_EXTERNAL_SYNC_TABLE, repo_key, _num)
        if not _r:
            return None
        return {
            "status": _r[0],
            "preassigned_number": _r[1],
            "issue_number": _r[2] or None,
            "attempts": int(_r[3] or 0),
            "next_retry_at": _r[4],
            "last_error": _r[5] or "",
            "created_at": _r[6] or "",
            "updated_at": _r[7] or "",
        }
    except Exception as _e:  # pragma: no cover - 读侧失败不阻断 detail
        log.debug(f"issue_external_sync: status read failed: {_e}")
        return None


def _begin_external_sync_degrade(*, repo_key: str, provider: str, owner: str,
                                 repo: str, title: str, body_text: str,
                                 assignee: str, creator: str, scene_id: str,
                                 scene_name: str, idempotency_key: str,
                                 trace_id: str, preassigned_number: int | None = None,
                                 credential_identity: str = "",
                                 identity_fallback: bool = False,
                                 trigger_pipeline: bool = True) -> dict:
    """请求周期降级：预分配号 + 落 pending 行 + 调度后台补挂，立即返回。"""
    _pre = preassigned_number or _allocate_preassigned_issue_number(repo_key)
    _sync_id = _insert_external_sync_row(
        repo_key=repo_key, owner=owner, repo=repo, provider=provider,
        preassigned_number=_pre, title=title, body_text=body_text,
        assignee=assignee, creator=creator, scene_id=scene_id, scene_name=scene_name,
        trigger_pipeline=trigger_pipeline)
    _schedule_external_sync_tick(2.0)
    return {
        "ok": True,
        "issue_id": _pre,
        "task_id": _pre,
        "issue_number": _pre,
        "created": True,
        "assignee": assignee,
        "is_subtask_mode": 0,
        "scene_id": scene_id,
        "scene_name": scene_name,
        "scene_name_source": "external_sync_pending" if scene_name else "",
        "credential_identity": credential_identity or "service",
        "identity_fallback": bool(identity_fallback),
        "trigger_pipeline": bool(trigger_pipeline),
        "idempotency_key": idempotency_key,
        "external_sync": {
            "status": "pending",
            "sync_id": _sync_id,
            "preassigned_number": _pre,
            "issue_number": None,
            "attempts": 0,
            "next_retry_at": 0,
            "last_error": "",
        },
        "message": ("任务已创建（平台已落库，issue_number 为预分配号；"
                    "GitCode Issue 异步补挂中，补挂失败不阻断建单）"),
        "trace_id": trace_id,
    }


def _gitcode_assignee_member_check(api_token: str, owner: str, repo: str, username: str) -> str:
    """Issue #649: 校验 assignee 是否为 GitCode 仓库成员（GET /collaborators/{u}/permission）。

    返回三态：
    - "member"     确认是成员（有协作者权限记录，可被指派）
    - "not_member" 确认非成员（上游 404）
    - "unknown"    无法判定（403/429/网络等）——放行交给上游 create 最终裁决，
                   避免「查询接口本身无权限」被误判成非成员而阻断合法请求。
    """
    import urllib.parse as _up
    import urllib.request as _ur
    import urllib.error as _uerr
    if not username or not api_token:
        return "unknown"
    _url = (f"https://gitcode.com/api/v5/repos/{owner}/{_up.quote(repo, safe='')}"
            f"/collaborators/{_up.quote(username, safe='')}/permission?access_token={api_token}")
    _req = _ur.Request(_url, headers={"Accept": "application/json"}, method="GET")
    try:
        with _ur.urlopen(_req, timeout=15) as _resp:
            _raw = _resp.read().decode(errors="replace")
        import json as _json
        _data = _json.loads(_raw) if _raw.strip() else {}
        # Gitee 系返回 {access_level, permission, role_name...}；access_level<=10 视为无实质权限
        _lvl = int(_data.get("access_level") or 0)
        return "member" if _lvl >= 20 else "not_member"
    except _uerr.HTTPError as e:
        if e.code == 404:
            return "not_member"
        log.warning(f"assignee member check undetermined (HTTP {e.code}): {username} @ {owner}/{repo}")
        return "unknown"
    except Exception as e:
        log.warning(f"assignee member check failed: {e}")
        return "unknown"

def _post_gitcode_issue(api_token: str, owner: str, repo: str, title: str,
                        body_text: str = "", assignee: str = "") -> dict:
    """创建 GitCode Issue（v5 实测：必须 access_token query + form-encoded，勿用 Bearer+JSON body）。

    Gitee 系 API 特点：POST /repos/{owner}/{repo}/issues?access_token=xxx
    body 为 application/x-www-form-urlencoded 的 title/body/assignee；
    JSON body 会返回 400 "body不能为空"（2026-08-21 实测）。
    """
    import json as _json
    import urllib.parse as _up
    import urllib.request as _ur
    import urllib.error as _uerr
    params = {"title": title}
    if body_text:
        params["body"] = body_text
    if assignee:
        params["assignee"] = assignee
    url = f"https://gitcode.com/api/v5/repos/{owner}/{repo}/issues?access_token={api_token}"
    req = _ur.Request(url, data=_up.urlencode(params).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded",
                               "Accept": "application/json"}, method="POST")
    try:
        with _ur.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return _json.loads(raw) if raw.strip() else {}
    except _uerr.HTTPError as e:
        raise RuntimeError(f"GitCode API POST issues failed ({e.code}): {e.read().decode(errors='replace')[:300]}")
    except _uerr.URLError as e:
        raise RuntimeError(f"Cannot reach GitCode API: {e.reason}")

def _post_github_issue(api_token: str, owner: str, repo: str, title: str,
                       body_text: str = "", assignee: str = "") -> dict:
    """创建 GitHub Issue（POST /repos/{owner}/{repo}/issues，JSON body + Bearer token）。"""
    from src.domains.mgmt.public import _github_req
    body = {"title": title}
    if body_text:
        body["body"] = body_text
    if assignee:
        body["assignees"] = [assignee]
    return _github_req("POST", f"https://api.github.com/repos/{owner}/{repo}/issues", api_token, body)

def _record_issue_edit(repo_key: str, owner: str, repo: str, issue_num: int,
                       body_text: str, fallback_provider: str) -> None:
    """多任务模式 patch issue body → issue_edit 台账（provider 由 repo_key 派生）。"""
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        from src.kernel.repo_key import parse_repo_key, to_repo_key
        provider = parse_repo_key(repo_key)[0] if repo_key else fallback_provider
        record_outbound(provider, to_repo_key(f"{owner}/{repo}", provider), "issue_edit",
                        str(issue_num), issue_number=str(issue_num),
                        content_hash=content_hash_md5(body_text))
    except Exception as _le:
        log.warning(f"outbound_ledger record (_record_issue_edit) failed: {_le}")

def _patch_issue_body(api_token: str, owner: str, repo: str, issue_num: int, body_text: str,
                      repo_key: str = ""):
    """PATCH Issue body（追加多任务模式标记）。GitCode 版。"""
    import urllib.request as _ur, urllib.error as _uerr, json as _json
    url = f"https://gitcode.com/api/v5/repos/{owner}/{repo}/issues/{issue_num}?access_token={api_token}"
    data = _json.dumps({"body": body_text}).encode()
    req = _ur.Request(url, data=data, headers={"Content-Type": "application/json", "Accept": "application/json"}, method="PATCH")
    try:
        with _ur.urlopen(req, timeout=15) as resp:
            _out = _json.loads(resp.read().decode()) if resp.read else {}
    except Exception:
        raise
    # Issue #453 台账（S21，第六轮补漏）：多任务模式 patch issue body → issue_edit 记账，
    # 编辑回声对账（原先 marker 检测在 GitCode 必 miss）
    _record_issue_edit(repo_key, owner, repo, issue_num, body_text, "gitcode")
    return _out

def _patch_issue_body_by_card(api_token: str, owner: str, repo: str, issue_num: int, body_text: str,
                              repo_key: str = "", provider: str = ""):
    """按平台卡改写 Issue 正文（单一写实现，无平台名字面分支）。

    路径/form/title 回取全部由 ``VcsApiClient.update_issue_body`` 按卡派生
    （owner_param=form + repo + title；gitlab=description；github/gitcode=JSON）。
    ``provider`` 由分派侧显式传入（不在本函数二次解析 repo_key，避免双真源）。

    ``VcsApiClient`` 的失败面**返回** ``{"error": ...}`` 而不抛异常，因此这里必须
    自己判定：失败时**不**记 ``issue_edit`` 台账（正文并未改写，记了会让编辑回声
    永久等不到回流）、留 WARNING 并抛出，交调用方既有 ``patch issue body failed``
    分支（旧实现抛 ``UpstreamAPIError``，语义一致）。
    """
    from src.domains.runtime.vcs.api_client import VcsApiClient
    if not provider:
        from src.kernel.repo_key import parse_repo_key
        provider = parse_repo_key(repo_key)[0] if repo_key else ""
    _out = VcsApiClient(provider, api_token, owner, repo).update_issue_body(issue_num, body_text)
    if not isinstance(_out, dict) or "error" in _out:
        _code = (_out or {}).get("error_code", "") if isinstance(_out, dict) else ""
        log.warning(f"patch_issue_body: provider={provider or '?'} {owner}/{repo}#{issue_num} "
                    f"failed (error_code={_code or 'unknown'}): {str(_out)[:200]}")
        raise RuntimeError(f"issue body patch failed: {_out}")
    _record_issue_edit(repo_key, owner, repo, issue_num, body_text, provider)
    return _out


def _issue_body_patch_writer(provider: str):
    """按平台卡选择 Issue 正文写链（不出现平台名字面分支）。

    - 有卡 → 卡驱动写链 ``_patch_issue_body_by_card``（``update_issue_body`` 按
      ``dialect``/``issue_write_form`` 派生 form+title / description / JSON）；
    - **已知平台但取卡失败**（卡被降级或装配抛错）→ 抛错，交调用方既有
      ``patch issue body failed`` WARNING 分支。绝不回落到 GitCode 主机：那会把
      Gitee/GitHub/GitLab 仓的 marker 连同别的平台 token 写到 gitcode.com；
    - 真正未知平台（无卡且不在已知平台名单）→ ``_patch_issue_body``（GitCode 历史
      写链，保持基线行为）。

    口径说明（CS2-04）：这里的「已知」**不是**「有 VCS 卡」的同义词，而是平台域
    公开契约 ``src.domains.platform.public.known_providers()``——存量三平台 ∪ 平台卡
    ∪ 登录渠道 ∪ 表内平台。登录渠道（如纯 OAuth 渠道）没有 VCS 卡，因此对本函数是
    「已知但无卡」→ 抛错（不回落到 GitCode）。调用方的 ``provider`` 来自
    ``parse_repo_key(repo_key)``（仓库托管平台），不会传入纯登录渠道。

    名单读取失败按 fail-closed 处理（CS3-08）：拿不到名单时无法区分「未知平台」与
    「已知平台取卡失败」，此时回落 GitCode 写链会重开本守卫要关闭的错投路径——
    一律抛错，交调用方 WARNING 分支。
    """
    card = None
    _card_error = None
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
    except Exception as _e:
        _card_error = _e
        log.warning(f"_issue_body_patch_writer: platform card lookup failed for "
                    f"{provider!r}: {_e!r}")
    if card is not None:
        from functools import partial
        return partial(_patch_issue_body_by_card, provider=provider)
    try:
        from src.domains.platform.public import known_providers
        _known = provider in set(known_providers())
    except Exception as _e:
        raise RuntimeError(
            f"issue body patch: known-platform lookup failed for {provider!r} ({_e!r})")
    if _known:
        raise RuntimeError(
            f"issue body patch: platform card unavailable for known platform {provider!r}"
            + (f" ({_card_error!r})" if _card_error is not None else ""))
    return _patch_issue_body


def _patch_issue_body_marker(api_token: str, provider: str, owner: str, repo: str,
                             issue_num: int, body_text: str, repo_key: str = ""):
    """多任务模式 marker 写入入口（在线程里执行）。

    写链选择 + 已知平台判定可能读到平台表（``known_providers()``），所以整段落在线程里，
    不在事件循环上同步触库；选链失败（已知平台取卡不可用）直接抛出，由
    ``create_task_via_issue`` 既有 WARNING 分支留痕。
    """
    writer = _issue_body_patch_writer(provider)
    return writer(api_token, owner, repo, issue_num, body_text, repo_key)


def _patch_github_issue_body(api_token: str, owner: str, repo: str, issue_num: int, body_text: str,
                             repo_key: str = ""):
    """PATCH Issue body（GitHub 版）。

    仅保留为**测试/历史兼容**入口（``test_issue_453_outbound_ledger`` 直调）；
    生产写链已统一收敛到 ``_patch_issue_body_by_card``（经
    ``VcsApiClient.update_issue_body`` 按卡派生形态），这里不再被
    ``_issue_body_patch_writer`` 选中。
    """
    from src.domains.mgmt.public import _github_req
    _out = _github_req("PATCH", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}",
                       api_token, {"body": body_text})
    # Issue #453 台账（S21，第六轮补漏）：GitHub 多任务模式 patch issue body → issue_edit 记账
    _record_issue_edit(repo_key, owner, repo, issue_num, body_text, "github")
    return _out

def create_standard_task(repo_key: str, title: str, description: str,
                         bot_token: str, assignee: str = "", labels=None) -> dict:
    """真实 GitCode Issue 创建 + 标准任务建档（onboarding 模块调用，与手动创建任务同一原子路径）。

    - 幂等：同仓库同标题 open Issue 已存在 → 不重复创建（复用 _find_open_issue_by_title）
    - 建档：ensure_issue_task（幂等，天然单条任务上下文消息）
    - token：bot_token 注入（onboarding 无登录用户上下文，用仓库 bot token）
    - 不额外写入任何消息：任务上下文消息只由 ensure_issue_task → _ensure_task_conversation 产生 1 条
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo, parse_repo_key
    repo_key = to_repo_key(repo_key)
    owner, rname = split_owner_repo(repo_key)
    _provider, _, _ = parse_repo_key(repo_key)
    if not title or not title.strip():
        return {"ok": False, "code": 400, "message": "任务标题必填"}
    if not bot_token:
        return {"ok": False, "code": 400, "message": "bot token 缺失"}
    if not assignee:
        assignee = owner or ""
    # Issue #344: 查重失败时返回明确错误，不抛异常中断 onboarding 流程
    # Issue #4450: 与 create_task_via_issue 同口径分流——401 才是 Bot Token 失效；
    # 403 = Token 权限不足/非成员（不再误报「Bot Token 可能失效」）；429 = 上游限流；
    # 无码/5xx = 上游不可用 → 降级建单（dedup_skipped）+ 后台补查重，不硬阻断。
    _dedup_skipped = False
    _dedup_skip_reason = ""
    try:
        issue_num = _find_open_issue_by_title(bot_token, owner, rname, title.strip(),
                                              provider=_provider)
    except RuntimeError as e:
        _dedup_code = _dedup_upstream_status(e)
        _observe_dedup_fail(_dedup_code)
        # 防泄露（#383/#395/#4169）：上游原文只落服务端日志
        log.warning(f"create_standard_task: dedup probe failed (repo={repo_key}, "
                    f"upstream_status={_dedup_code or 'nocode'}): {e}")
        from src.domains.runtime.vcs.token_error import is_auth_error_exc, BOT_TOKEN_INVALID_MSG
        if is_auth_error_exc(e):
            return {"ok": False, "code": 401, "message": f"查重失败，{BOT_TOKEN_INVALID_MSG}"}
        if _dedup_code == 403:
            return {"ok": False, "code": 403,
                    "message": "查重失败：Token 权限不足或非成员（上游 403），"
                               "请检查仓库 Bot Token 权限"}
        if _dedup_code == 429:
            return {"ok": False, "code": 429, "retryable": True,
                    "message": "查重失败：上游限流（429），请稍后重试"}
        if not _dedup_is_degradable(_dedup_code):
            # 其它 4xx：不猜归因，保留 502 网关语义但不回吐上游原文
            return {"ok": False, "code": 502,
                    "message": f"查重失败：上游返回异常（HTTP {_dedup_code}），请稍后重试"}
        # 无码/5xx → 降级建单：查重是读、建单是写，上游抖动不硬阻断 onboarding
        _dedup_skipped = True
        _dedup_skip_reason = _dedup_skip_reason_for(_dedup_code)
        issue_num = None
        log.warning(f"create_standard_task: dedup degraded (dedup_skipped=true, "
                    f"reason={_dedup_skip_reason}) repo={repo_key} — proceed to create, "
                    f"background recheck scheduled")
    created = False
    if issue_num is not None:
        # 已有同标题 open Issue → 直接建档（幂等：不再重复创建 Issue）
        # S70：gitee 字符串 ident 保持原生形态（int() 强转必炸）。
        from src.domains.runtime.vcs.api_client import _native_issue_number
        issue_num = _native_issue_number(issue_num)
    else:
        # D21/S32：统一命令层建 Issue（存量平台内部委托 _post_*，gitee 走卡路径）
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _client = VcsApiClient(_provider, bot_token, owner, rname)
        resp = _client.create_issue(title.strip(), (description or "").strip(), assignee=assignee)
        n = None
        if isinstance(resp, dict):
            n = resp.get("number") or resp.get("iid") or resp.get("id")
        if not n:
            return {"ok": False, "code": 502,
                    "message": f"创建 Issue 失败（响应无 issue number）: {str(resp)[:200]}"}
        # S70：gitee 字符串 ident 保持原生形态。
        from src.domains.runtime.vcs.api_client import _native_issue_number as _nin
        issue_num = _nin(n)
        # Issue #453 代发台账（写点6/7）：建任务主通道入账
        try:
            from src.kernel.outbound_ledger import record_outbound, content_hash_md5
            record_outbound(_provider, repo_key, "issue", str(issue_num), issue_number=str(issue_num),
                            content_hash=content_hash_md5((description or "").strip()))
        except Exception as _le:
            log.warning(f"outbound_ledger record (create_standard_task) failed: {_le}")
        created = True
        # Issue #3250：写回查重索引
        try:
            from src.domains.runtime.vcs.api_client import remember_open_issue_title
            remember_open_issue_title(_provider, owner, rname, title.strip(), issue_num)
        except Exception:
            pass
    # Issue #4450：查重降级建单 → 后台补查重（确认重复 → 自动关单 + 回链原单）
    if _dedup_skipped and created:
        _schedule_post_create_dedup_recheck_thread(bot_token, _provider, owner, rname,
                                                   title.strip(), issue_num)
    task_id = ensure_issue_task(repo_key, issue_num, title.strip(), description or "",
                                assignee=assignee, event_type="onboarding")
    if not task_id:
        return {"ok": False, "code": 500, "message": "任务建档失败"}
    # task_id 语义 = 需求卡片 issue.id（issues_center P2：主字段 issue_id，兼容保留 task_id）
    _out = {"ok": True, "issue_id": task_id, "task_id": task_id,
            "issue_number": issue_num, "created": created,
            "message": "任务已创建（Issue 已同步）" if created else "任务已创建（复用已有 Issue）"}
    # Issue #4450：降级建单的返回标记（调用方/看板可对账「这单没查重」）
    if _dedup_skipped:
        _out["dedup_skipped"] = True
        _out["dedup_skip_reason"] = _dedup_skip_reason
        _out["message"] += "（查重降级：上游查重暂不可用，已建单并安排后台补查重；如确认重复将自动关单并回链原单）"
    return _out

def _knowledge_warm_budget() -> float:
    """Issue #2132 B1 建单预热时延预算（秒），env KNOWLEDGE_WARM_BUDGET_SEC 可调。

    非法/非正数回退默认 0.8s；预热是纯缓存优化，不能占满「建单 < 2s」的验收预算。
    """
    try:
        _v = float(os.environ.get("KNOWLEDGE_WARM_BUDGET_SEC", "0.8"))
    except (TypeError, ValueError):
        return 0.8
    return _v if _v > 0 else 0.8


# 后台预热任务强引用（asyncio 只弱引用任务，不留引用会被 GC 掉）
_knowledge_warm_tasks: set = set()


async def _issue_opened_pipeline_trigger(repo_key: str, owner: str, rname: str, issue_num,
                                          title: str, creator_login: str, is_github: bool) -> dict:
    """Issue #3621：issue_opened 同步触发共用路径（建单直发与挂单后续首次触发复用同一实现）。

    方案 D（duplicate-issue-opened-event-fix-design.md）：按平台发原生 payload，
    使补发事件与对应平台真实 webhook 形态一致（可读性/排查 + 去重指纹一致），
    不再对 GitCode 也发 GitHub 格式合成 payload 造成「GitHub 事件」误判。
    Issue #343/#649: pipeline 创建人 = 创建者 external_login（creator_login），
    与 assignee 解耦——不传 assignee 时创建人字段仍正确，不再回填 assignee。
    Issue #453：内部同步触发标记（跳过台账判定）——payload 为内部构造，非 webhook
    回流；台账检查会命中并拦掉触发，_grape_internal_trigger 让读侧跳过台账判定
    （同步触发是我们自己要开工，与 webhook 回流去重语义相反）。
    扫雷⑩ S3：调用方多为 async 处理器，run_pipeline 同步全量执行会阻塞事件循环
    ——to_thread 卸载到线程池，语义保持同步等待完成。
    返回 run_pipeline 结果 dict（含 seq）。
    """
    import json as _pipe_json
    _assign = creator_login or ""
    if is_github:
        _pipe_payload = {
            "action": "opened",
            # D102-O 同族收口：issue number 原生保形（gitee 等平台为字符串
            # ident，int() 强转会炸同步触发——实弹 IKTVZQ）；流水线进程内
            # ident 链已字符串化（D102-G），此处直传原生形态
            "issue": {"number": issue_num, "title": title,
                      "user": {"login": _assign} if _assign else {}},
            "repository": {"full_name": f"{owner}/{rname}"},
            "sender": {"login": _assign} if _assign else {},
        }
        _pipe_headers = {"Content-Type": "application/json", "X-GitHub-Event": "issues"}
    else:
        _pipe_payload = {
            "object_kind": "issue",
            "object_attributes": {"iid": issue_num, "title": title,
                                  "action": "open"},
            "project": {"path_with_namespace": f"{owner}/{rname}"},
            "user": {"username": _assign} if _assign else {},
        }
        _pipe_headers = {"Content-Type": "application/json", "X-Gitcode-Event": "issue_opened"}
    _pipe_payload["_grape_internal_trigger"] = True
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline
    return await asyncio.to_thread(
        run_pipeline, _pipe_json.dumps(_pipe_payload).encode(), _pipe_headers,
        account=repo_key, repo_key_override=repo_key)


def _pending_trigger_event_count(repo_key: str, issue_num) -> int:
    """挂单触发相关事件的计数（runtime 域连接；用于失败/成功后的落地校验）。

    Issue #3621 复审：仅统计触发类事件（Issue/PR 实体事件），排除仓库订阅等
    旁路事件——否则订阅事件会误判 409「已有流水线事件」。
    """
    from src.domains.runtime.vcs.event_types import ALL_ISSUE_EVENTS, ALL_PR_EVENTS
    _types = tuple(set(ALL_ISSUE_EVENTS) | set(ALL_PR_EVENTS))
    _ph = ",".join("?" * len(_types))
    with db_lock:
        c = _rt_db.cursor()
        c.execute(f"SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=? "
                  f"AND event_type IN ({_ph})",
                  (repo_key, f"#{issue_num}", *_types))
        return int(c.fetchone()[0] or 0)


def _rollback_pending_issue_trigger(repo_key: str, issue_num) -> bool:
    """触发失败时回滚已认领的 created→vod（仅当仍为 vod 且未落事件）；返回是否回滚。

    与认领同在 ``db_lock`` + runtime 域连接上完成，回滚后该单可再次触发（不卡死）。
    Issue #3621 复审：run_pipeline 内 set_issue_stage 可能已把 status 同步为 processing，
    无事件回滚时须一并恢复 status=active；但 cancelled/completed 为终态，不复活。
    """
    with db_lock:
        c = _rt_db.cursor()
        # 复审：仅触发类事件落地才视为入链成功不回滚（旁路/订阅事件不阻断回滚）
        if _pending_trigger_event_count(repo_key, issue_num):
            return False
        c.execute(
            "UPDATE issue SET stage='created', owner_agent=?, no_dispatch=1, "
            f"status=CASE WHEN status IN ('cancelled','completed','{FAILED_ISSUE_STATUS}') "
            "THEN status ELSE 'active' END, "
            "updated_at=datetime('now') "
            "WHERE repo_key=? AND issue_number=? AND stage='vod'",
            (_STAGE_CREATED_OWNER, repo_key, str(issue_num)))
        _rolled = c.rowcount
        _rt_db.commit()
    return bool(_rolled)


def _claim_pending_issue_created(repo_key: str, issue_num, issue_id: str):
    """同步临界区：Issue stage/status 校验 + 事件计数 + CAS 认领 created→vod。

    Issue #3621：逻辑与原来同锁同事务，唯一变化是**不在 async 函数里直接持 db_lock**
    （同步阻塞锁会卡住事件循环，async-blocking 棘轮 A6/A7）；调用方用 asyncio.to_thread。
    返回 (issue_row, claimed_rowcount)。
    """
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT stage, title, created_by, assignee, status, id FROM issue "
                  "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                  (repo_key, str(issue_num)))
        _row = c.fetchone()
        if not _row:
            raise HTTPException(status_code=404, detail={"code": 404,
                                                         "message": f"Issue #{issue_num} 需求卡片不存在，无法触发"})
        _stage = str(_row[0] or "")
        _status = str(_row[4] or "")
        if _status in ("cancelled", "completed"):
            raise HTTPException(status_code=400, detail={"code": 400,
                                                         "message": f"Issue #{issue_num} status={_status}，终态需求不可触发"})
        if _stage != "created":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": f"Issue #{issue_num} 当前 stage={_stage or '未知'}，仅未入链的挂单（stage=created）可触发"})
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=?", (repo_key, issue_id))
        _evt_count = int(c.fetchone()[0] or 0)
        if _evt_count:
            # 复核：仅触发类事件才算入链（排除仓库订阅等旁路事件，防误判 409）
            _evt_count = _pending_trigger_event_count(repo_key, issue_num)
        if _evt_count:
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": f"Issue #{issue_num} 已有流水线事件，不重复入链"})
        # 条件 UPDATE 认领：并发下仅一个请求能把 created 切到 vod；
        # status 并发取消窗口由 CAS 条件兜底（取消只改 status 不改 stage）
        c.execute("UPDATE issue SET stage='vod', owner_agent='vod', no_dispatch=0, "
                  "updated_at=datetime('now') "
                  "WHERE repo_key=? AND issue_number=? AND stage='created' "
                  "AND status NOT IN ('cancelled','completed')",
                  (repo_key, str(issue_num)))
        _claimed = c.rowcount
        _rt_db.commit()
    return _row, _claimed


def _pending_issue_status_row(repo_key: str, issue_num):
    """同步读：认领失败后回查 issue.status（用于区分并发取消 400 / 并发触发 409）。"""
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                  (repo_key, str(issue_num)))
        return c.fetchone()


async def trigger_pending_issue_pipeline(repo_key: str, issue_num, actor: str = "",
                                         operator_id: "str | int" = 0,
                                         route_issue_id: int = 0) -> dict:
    """Issue #3621：对 ``trigger_pipeline=false`` 建出的挂单（stage=created）首次触发入链。

    复用建单直发的 issue_opened 同步触发路径（``_issue_opened_pipeline_trigger``），
    触发后行为与直接建单一致（stage 切换到 vod、产生同形态 issue_opened 事件）。
    幂等/一致性保护：
    - stage 非 ``created`` → 409（已入链/已收敛，不重复入链）
    - status 为 ``cancelled``/``completed`` → 400（终态不可触发；Issue #3621 复审：
      状态校验并入同锁认领，与并发取消窗口原子互斥）
    - 该 issue 已存在触发类流水线事件 → 409（防重复触发产生重复事件）
    - stage/status 校验、事件计数、`created→vod` 认领在同一锁/事务内完成；认领是
      条件 UPDATE（CAS，含 status NOT IN ('cancelled','completed')），并发触发/并发
      取消仅一个成功，其余 400/409，不会重复入链
    - 触发失败（抛错或未落事件）→ 回滚为 stage=created（无事件时，status 恢复
      active、保留终态），可重试，不卡死
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    owner, rname = split_owner_repo(repo_key)
    _issue_id = f"#{issue_num}"
    # 1) 状态/事件校验 + 2) 原子认领 created→vod（同一 db_lock/事务；用 runtime 域连接）
    # 事件循环保护：db_lock 是同步阻塞资源，放到线程里跑，避免卡住 async 处理链（async-blocking 棘轮 A6）
    _row, _claimed = await asyncio.to_thread(
        _claim_pending_issue_created, repo_key, issue_num, _issue_id)
    if not _claimed:
        # 认领失败：并发取消 → 400；并发触发/其它 → 409
        _cur = await asyncio.to_thread(_pending_issue_status_row, repo_key, issue_num)
        if _cur and str(_cur[0] or "") in ("cancelled", "completed"):
            raise HTTPException(status_code=400, detail={"code": 400,
                                                         "message": f"Issue #{issue_num} status={_cur[0]}，终态需求不可触发"})
        raise HTTPException(status_code=409, detail={"code": 409,
                                                     "message": f"Issue #{issue_num} 已被其它触发认领，不重复入链"})
    _title = str(_row[1] or "")
    _creator = (str(_row[2] or "") or actor or "").strip()
    _db_issue_id = int(_row[5] or 0)

    def _audit_triggered(seq: int) -> None:
        """QA C3（#3913）：created→vod 首次触发入链留审计；失败仅告警不阻断。"""
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_pipeline_triggered_from_created",
                      operator_id=(operator_id or 0),
                      detail={"repo_key": repo_key,
                              "issue_id": (route_issue_id or _db_issue_id),
                              "issue_number": issue_num,
                              "from_stage": "created", "to_stage": "vod",
                              "actor": (actor or _creator or ""),
                              "seq": int(seq or 0)})
        except Exception as _ae:
            log.warning(f"trigger_pending: audit log failed for #{issue_num}: {_ae}")

    # 3) 走同一同步触发路径；失败/未落事件 → 回滚为 created 以便重试
    try:
        _pipe_result = await _issue_opened_pipeline_trigger(
            repo_key, owner, rname, issue_num, _title, _creator, repo_key.startswith("github:"))
    except Exception as _e:
        # run_pipeline 可能已落事件后才抛错：事件已存在即视为入链成功（不误报失败）
        if _pending_trigger_event_count(repo_key, issue_num):
            log.warning(f"trigger_pending: pipeline raised after event landed for #{issue_num}: {_e}")
            _audit_triggered(0)
            return {"ok": True, "issue_number": issue_num, "stage": "vod", "seq": 0}
        _rolled = _rollback_pending_issue_trigger(repo_key, issue_num)
        log.warning(f"trigger_pending: pipeline raised for #{issue_num}, rolled_back={_rolled}: {_e}")
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": ("流水线触发失败，已回滚为待触发状态，可重试" if _rolled
                        else "流水线触发失败，请检查流水线事件后再试")})
    _seq = int((_pipe_result or {}).get("seq", 0) or 0)
    _evt_after = _pending_trigger_event_count(repo_key, issue_num)
    if not _evt_after:
        _rolled = _rollback_pending_issue_trigger(repo_key, issue_num)
        log.warning(f"trigger_pending: no event after pipeline for #{issue_num}, rolled_back={_rolled}")
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": ("流水线未落事件，已回滚为待触发状态，可重试" if _rolled
                        else "流水线未落事件，请检查流水线事件后再试")})
    log.info(f"trigger_pending: triggered pipeline for #{issue_num}, seq={_seq}")
    _audit_triggered(_seq)
    return {"ok": True, "issue_number": issue_num, "stage": "vod", "seq": _seq}


def _is_upstream_timeout(exc: Exception) -> bool:
    """判断异常是否为上游超时（socket 超时 / 请求级放弃 / urllib 超时包装）。

    Issue #3349：建单超时必须走「对账 + 504 可判别失败」分支，不能与普通 5xx 混淆。
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    _msg = str(exc).lower()
    return "timed out" in _msg or "timeout" in _msg


async def _run_upstream(fn, *args, abandon_after: float = CREATE_UPSTREAM_TIMEOUT, **kwargs):
    """同步上游调用卸载到工作线程，并施加请求级放弃阈值（Issue #3349）。

    事件循环只等 ``await``，线程里跑的是同步 urllib/requests；超过 ``abandon_after``
    立刻释放事件循环与请求。线程内的调用无法真正中断（可能仍在完成），因此调用方在
    超时分支必须做一次对账探针，避免把「其实已建成」当成失败。
    """
    return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=abandon_after)


async def _reconcile_created_issue(api_token: str, owner: str, repo: str, title: str,
                                   provider: str = "gitcode") -> int | None:
    """建单超时后的对账探针：确认上游是否其实已经建成（Issue #3349）。

    只查 VCS 最新一页（有界、短超时），命中即按建成处理（写台账 + 返回成功），
    从而把「超时但已建成」和「超时且未建成」区分开；探针自身失败返回 None，
    由调用方返回 504（retryable + 幂等键），重试会先查重，不会重复建单。
    """
    try:
        return await _run_upstream(
            _find_open_issue_by_title_vcs, api_token, owner, repo, title,
            provider=provider, max_pages=1, timeout=CREATE_RECONCILE_TIMEOUT,
            abandon_after=CREATE_RECONCILE_TIMEOUT + RECONCILE_ABANDON_GRACE)
    except Exception as e:
        log.warning(f"create reconcile probe failed (report upstream_timeout): {e}")
        return None


def _task_preflight_required() -> bool:
    """普通建单是否强制用户 Git token（默认关闭，运营可显式开启）。"""
    return str(os.getenv("GRAPE_TASK_PREFLIGHT_REQUIRED", "0")).strip().lower() in (
        "1", "true", "on", "yes")


def _require_task_git_token(repo_key: str, user: dict) -> None:
    """可选强预检：开启后，普通建单前必须已有用户本人 VCS token。"""
    if not _task_preflight_required():
        return
    if is_internal(user):
        return  # 平台内部派发不走用户凭据
    from src.api.deps import get_user_token_for_repo
    tok = get_user_token_for_repo(repo_key, str(user.get("username") or ""),
                                  str(user.get("id") or ""))
    if tok:
        return
    raise HTTPException(status_code=424, detail={
        "code": 424, "error_code": "TASK_GIT_TOKEN_NOT_CONFIGURED",
        "message": "当前用户未配置可用的 Git token；请先在设置中配置后再建单",
        "repo_key": repo_key,
        "settings_endpoint": "/api/settings/credentials"})


def _flat_issue_payload(owner: str, repo: str, issue_num, title: str,
                        user: dict) -> dict:
    """平铺 issue 载荷（github_web 方言 / GitHub 专用后端 / gitee_v5 家族）。

    三种入口此前各写一份同样的 dict；抽此处后新增字段只改一处（QA F2）。
    """
    return {
        "action": "opened",
        "issue": {"number": issue_num, "title": title, "user": dict(user)},
        "repository": {"full_name": f"{owner}/{repo}"},
        "sender": dict(user),
    }


def _nested_issue_payload(owner: str, repo: str, issue_num, title: str,
                          assignee_login: str) -> dict:
    """嵌套 issue 载荷（object_kind=issue：GitCode 专用后端 / gitlab_v4 方言）。"""
    return {
        "object_kind": "issue",
        "object_attributes": {"iid": issue_num, "title": title, "action": "open"},
        "project": {"path_with_namespace": f"{owner}/{repo}"},
        "user": {"username": assignee_login} if assignee_login else {},
    }


def _internal_issue_trigger_contract(provider: str, owner: str, repo: str,
                                    issue_num, title: str, assignee_login: str):
    """内部同步触发（建单直调 run_pipeline）按**平台卡**构造载荷与事件头（D3）。

    返回 (payload, headers)。payload 形态与对应平台真实 webhook 一致，使事件
    ``source`` 记为真实 provider（此前 Gitee/GitLab 统一落 GitCode 头 → source=gitcode）。

    - 专用后端（gitcode/github/gitlab）：沿用各自历史载荷形态；
    - 纯配卡后端（gitee 等 GenericBackend）：按 ``card.webhook_dialect`` 取形态
      （github_web=平铺 / gitee_v5=平铺 / gitlab_v4=嵌套 object_kind）。
    """
    from src.kernel.repo_key import parse_repo_key as _prk
    _provider = provider or (_prk(f"{owner}/{repo}")[0] if owner or repo else "")
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        _card = get_platform_card(_provider)
    except (ImportError, AttributeError) as e:
        # 代码不一致（模块/符号缺失）——与「该平台没建卡」不是一类，必须留痕
        log.warning(f"_internal_issue_trigger_contract: platform card code mismatch "
                    f"for provider={_provider!r} ({type(e).__name__}: {e!r}); "
                    f"falling back to default event header")
        _card = None
    except Exception as e:
        # 预期面：未登记/未建卡的 provider（get_platform_card 返回 None 或抛校验错）
        log.warning(f"_internal_issue_trigger_contract: no usable platform card for "
                    f"provider={_provider!r} ({type(e).__name__}: {e!r}); "
                    f"falling back to default event header")
        _card = None
    _header_key = getattr(_card, "event_header", "") or f"X-{_provider.capitalize()}-Event"
    _dialect = str(getattr(_card, "webhook_dialect", "") or "")

    _user = {"login": assignee_login} if assignee_login else {}
    # github_web：GitHub 平铺形态
    if _dialect == "github_web":
        payload = _flat_issue_payload(owner, repo, issue_num, title, _user)
        headers = {"Content-Type": "application/json", _header_key: "issues"}
    elif _dialect == "gitlab_v4":
        payload = _nested_issue_payload(owner, repo, issue_num, title, assignee_login)
        headers = {"Content-Type": "application/json", _header_key: "Issue Hook"}
    else:
        # gitee_v5：Gitee 真实 issue 载荷是平铺（action/issue/repository/sender）；
        # GitCode 专用后端仍用 object_attributes 嵌套形态（其 backend 认该形态）。
        try:
            from src.domains.runtime.vcs.github import GitHubBackend as _GHB
            from src.domains.runtime.vcs.dialects import GenericBackend as _GenericBackend
            from src.domains.runtime.vcs.adapter import get_backend as _get_backend
            _backend = _get_backend(_provider)
        except (ImportError, AttributeError) as e:
            # 代码不一致（后端类/工厂符号缺失）——载荷形态会静默退回嵌套分支，必须留痕
            log.warning(f"_internal_issue_trigger_contract: backend code mismatch "
                        f"for provider={_provider!r} ({type(e).__name__}: {e!r}); "
                        f"falling back to nested issue payload")
            _backend = None
        except Exception as e:
            # 预期面：未登记后端的 provider（按嵌套载荷兜底）
            log.warning(f"_internal_issue_trigger_contract: no backend for "
                        f"provider={_provider!r} ({type(e).__name__}: {e!r}); "
                        f"falling back to nested issue payload")
            _backend = None
        # GitHub 专用类与 github 方言的纯配卡后端都吃平铺载荷；GitCode 专用类
        # 仍用 object_attributes 嵌套形态（其 backend 认该形态）。
        if isinstance(_backend, (_GHB, _GenericBackend)):
            payload = _flat_issue_payload(owner, repo, issue_num, title, _user)
            headers = {"Content-Type": "application/json", _header_key: "Issue Hook"}
        else:
            payload = _nested_issue_payload(owner, repo, issue_num, title, assignee_login)
            headers = {"Content-Type": "application/json", _header_key: "issue_opened"}
    # Issue #453：内部同步触发标记（跳过台账判定——同步触发是我们自己要开工）
    payload["_grape_internal_trigger"] = True
    return payload, headers


async def create_task_via_issue(body: TaskCreateBody, user: dict = Depends(get_current_user_or_api_key)):
    """Task Center 新建任务：同步在 GitCode 仓库创建 Issue，并按既有流程建档。

    端点 `POST /api/tasks/create` 已废弃移除（Phase C2，见 issues-api-execution-plan.md）——
    对外统一入口为 `POST /api/issues/{owner}/{repo}`（issues.py 复用本逻辑）。
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    if not body.repo_key or not body.title.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库和标题必填"})
    if not (body.description or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "任务描述必填"})
    repo_key = to_repo_key(body.repo_key)
    _require_task_git_token(repo_key, user)
    owner, rname = split_owner_repo(repo_key)
    # provider 分流：github: → GitHub API，gitcode: → GitCode API
    _is_github = repo_key.startswith("github:")
    # D35/S55：provider 由 repo_key 前缀派生（gitee 不再折叠为 gitcode）
    from src.kernel.repo_key import parse_repo_key as _prk_d35
    _provider = _prk_d35(repo_key)[0]
    # _preauth_token: autopilot 等内部调用（auth_type=api_key/internal）预注入 bot token
    # JWT 登录用户的 token 是 session JWT 不是 GitCode API token，不能走此路径
    # grape_ 前缀的是用户级 API Key（CLI 用户），同样不是 GitCode token，不能走此路径
    _preauth_token = ""
    # token 来源标记（Issue #3427 复审 Spec-1）：
    # _resolver_source: 单点解析器命中层（rc/global/user），空 = 解析器未命中；
    # _token_from_user_fallback: legacy 用户 token 兜底是否真正提供了本次 token。
    _resolver_source = ""
    _token_from_user_fallback = False
    _fell_back = False  # 403 回落后写身份已切到解析器凭据（评审 C-1：独立标记，勿混用来源）
    if (is_api_key(user) or is_internal(user)) and user.get("token"):
        _token_val = user["token"]
        if not _token_val.startswith("grape_"):
            _preauth_token = _token_val
    if _preauth_token:
        api_token = _preauth_token
    else:
        # D107 后续（2026-11-26）：提单是「人」的动作，创建者必须落在提单人自己的
        # 平台身份上。Issue #3427 解析器顺序 rc(bot) -> global -> user，其中 user 层
        # 取的是 managed_repos.host_user_id（凭据归属者，不是调用者），路径 A 则是
        # bot——协作者/组织成员提单会挂在托管者或 bot 名下（与 gitcode 链不对称）。
        # 现口径：先取当前登录用户的平台凭据；缺席才走 #3427 单点解析器（保留
        # probe 探活与分层 error_code，路径 A 无个人凭据的仓库仍可提单）。
        # 调用者凭据取法走 human_token 单一入口（与澄清/关单链同源，避免两处漂移）
        from src.domains.runtime.vcs.human_token import user_token as _caller_token_for_repo
        # 凭据读取含 DB 读 + 临近过期预刷新（可能出站），不得在事件循环上同步执行。
        _caller_token = await asyncio.to_thread(_caller_token_for_repo, repo_key, user) or ""
        if _caller_token:
            api_token = _caller_token
            _token_from_user_fallback = True
            _resolver_source = "caller"
            log.info(f"create_task: caller credential hit repo={repo_key}")
        else:
            # Issue #3427（复审 Spec-1）：建单入口与 host 同口径——单点解析器首选
            # （固定顺序 rc → global → user，probe=True 对命中 token 探活，过期但
            # 非空的 bot token 也能暴露为 TOKEN_REJECTED_UPSTREAM → 401）。
            # 用户 token 仅在解析器全链未命中（TOKEN_MISSING / TOKEN_DECRYPT_FAILED）
            # 时兜底；解析器已判 401 时禁止兜底（继续用同一失效 token 只会再失败）。
            # github / gitcode / gitee 等所有 provider 分支同口径（含分层 error_code）。
            from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
            from src.kernel.credential_errors import (CredentialErrorCode,
                                                      credential_error_code_for,
                                                      credential_error_detail_for)
            _p_name = _provider
            try:
                from src.domains.runtime.vcs.platform_card import get_platform_card
                _c = get_platform_card(_provider)
                _p_name = (_c.name if _c else _provider) or _provider
            except Exception as _e:
                log.debug(f"platform card lookup failed: {_e}")
            api_token = ""
            _cred = resolve_credential_detailed(repo_key, probe=True)
            if _cred and _cred.ok and _cred.token:
                log.info(f"create_task: credential resolver hit "
                         f"source={_cred.source} repo={repo_key}")
                api_token = _cred.token
                _resolver_source = _cred.source or ""
            elif (credential_error_code_for(_cred)
                    in (CredentialErrorCode.TOKEN_MISSING.value,
                        CredentialErrorCode.TOKEN_DECRYPT_FAILED.value)):
                # 兜底：用户 token（get_user_token_for_repo 按 repo_key 前缀派生
                # provider——S70/D37 口径：gitee 仓不折叠为 gitcode 链）。
                from src.api.deps import get_user_token_for_repo
                api_token = get_user_token_for_repo(repo_key, user["username"],
                                                    user_id=str(user.get("id") or ""))
                _token_from_user_fallback = bool(api_token)
                if api_token:
                    _resolver_source = "caller"
            if not api_token:
                # Spec：按错误码分层返回 400/401（status 取 detail["code"]）
                _detail = credential_error_detail_for(_cred, _p_name)
                raise HTTPException(status_code=_detail["code"], detail=_detail)

    # 是否使用「用户自己的 GitCode token」：用于 401 时区分「用户登录失效」（引导重新绑定）
    # 与「仓库 bot token 失效」（提示检查仓库 Bot Token 配置）两套文案。
    # Issue #3427 复审 Spec-1：按 token 实际来源判定——仅 legacy 用户 token 兜底命中
    # 或解析器 source=user（用户身份）时为 True；rc/global bot 来源 401 属仓库 bot
    # 配置问题，走 bot-token 文案/分层码，不触发用户刷新与 OAuth 跳转。
    # GitHub 语境下 source=user 同样是用户凭据失效（需 401，不得当 bot 502），
    # 但 GitHub 无 GitCode OAuth 刷新链路——下方 401 分支对 _is_github 单独文案、
    # 不返回 action=reauth_required（复审 Spec-2）。
    _using_user_token = ((not _preauth_token)
                         and (_token_from_user_fallback
                              or _resolver_source in ("caller", "user")))
    # Issue #649: assignee 不再默认填创建者——非成员默认指派会触发上游 403，
    # 误导排查方向。不传 assignee 时留空，由仓库方后续分派；显式传入时走下方成员资格预校验。
    assignee = (body.assignee or "").strip()
    # 内部流程（场景归属 issue_creator / pipeline 事件创建人）仍需要创建者的平台登录名，
    # 单独解析 _creator_login，绝不回填到 assignee（Issue #343: external_login 优先）。
    _creator_login = user["username"]
    try:
        from src.domains.mgmt.public import list_platform_links
        _provider_name = _provider
        # A 批：创建者平台登录名取"身份行 ∪ PAT 凭据域"（PAT 的 login 同样有效）
        for ident in list_platform_links(user["id"]):
            if ident.get("provider") == _provider_name and ident.get("external_login"):
                _creator_login = ident["external_login"]
                break
    except Exception:
        pass  # 查不到就用 grape username fallback
    # Issue #3349: 建单幂等键（沿用查重键 owner/repo/title）——随 409/502/504 响应返回，
    # 调用方重试时可直接对账「上一发到底有没有建成」。
    _idempotency_key = f"{owner}/{rname}/{body.title.strip()}"
    # Issue #649: 本次建单请求级 trace_id（错误响应附带，便于排查定位）
    # Issue #4450: 生成点上移到查重之前——查重失败（401/403/429/502）的响应也要携带。
    import uuid as _uuid
    _trace_id = f"tr_{_uuid.uuid4().hex[:16]}"
    # Issue #4450：查重降级标记（无码/5xx → 退避重试仍失败 → 降级建单 + 后台补查重）
    _dedup_skipped = False
    _dedup_skip_reason = ""
    # 1) 幂等：同 title open issue 已存在 → 提示用户任务已存在
    # Issue #343: 查重失败（token 失效）时给明确提示，不静默放行导致重复建单
    # Issue #3349: 查重（台账查询 + 可能的有界 VCS 探针）是同步 IO，必须离开事件循环，
    # 否则上游变慢时单个建单请求会独占事件循环、并发建单整体排队 → 网关 502。
    try:
        # 同步 urllib 出站调用必须离开事件循环（否则 GitCode 慢响应会把整个进程卡住，
        # 实测单次 15~20s 期间所有 UI 请求一起排队）
        issue_num = await asyncio.to_thread(
            _find_open_issue_by_title, api_token, owner, rname, body.title.strip(),
            provider=_provider, timeout=DEDUP_UPSTREAM_TIMEOUT)
    except RuntimeError as _dedup_err:
        from src.domains.runtime.vcs.token_error import is_auth_error_exc, BOT_TOKEN_INVALID_MSG, GITCODE_USER_TOKEN_INVALID_MSG
        # Issue #4450: 查重异常按上游状态码分流，不再折叠 502——GitCode 的
        # 「凭据无权/非成员」用 403 表达（24h 66 次），此前永远进不了 401 分支；
        # 429 = 上游限流；无码/5xx = 上游不可用 → 退避重试一次 → 仍失败降级建单。
        _dedup_code = _dedup_upstream_status(_dedup_err)
        # Spec-4：指标 issue_create_dedup_failed{code}（未安装收集器时 no-op）
        _observe_dedup_fail(_dedup_code)
        # 防泄露（#383/#395/#4169）：上游原文只落服务端日志，响应体只留短提示 + trace_id
        log.warning(f"create_task: dedup probe failed (repo={repo_key}, "
                    f"upstream_status={_dedup_code or 'nocode'}): {_dedup_err}")
        # D107 后续：调用者凭据在查重阶段被上游 403（非成员/无读权限）时，
        # 先用 #3427 单点解析器（仓库/平台 bot）凭据重查一次——否则「用户有
        # OAuth 但不是仓库成员」的路径 A 场景会停在查重这一步（#4450 会判
        # 硬错误）。只有重查仍失败才交下方 #4450 的状态码分流。
        # 显式 assignee 时不回落（403 往往是成员资格问题，换身份会掩盖真实原因）。
        if (_dedup_code == 403 and (not _preauth_token) and _token_from_user_fallback
                and not (body.assignee or "").strip()):
            _fb_token = ""
            try:
                from src.domains.mgmt.auth.credential_resolver import (
                    resolve_credential_detailed as _resolve_fb_dedup)
                _fb = await asyncio.to_thread(_resolve_fb_dedup, repo_key, probe=False)
                _fb_token = (_fb.token if (_fb and _fb.ok and _fb.token) else "")
            except Exception as _fb_err:
                log.warning(f"create_task: 查重 403 回落取凭据失败: {_fb_err}")
            if _fb_token and _fb_token != api_token:
                try:
                    issue_num = await asyncio.to_thread(
                        _find_open_issue_by_title, _fb_token, owner, rname,
                        body.title.strip(), provider=_provider, timeout=DEDUP_UPSTREAM_TIMEOUT)
                except RuntimeError as _dedup_err_fb:
                    _dedup_err = _dedup_err_fb
                    _dedup_code = _dedup_upstream_status(_dedup_err_fb)
                    # 指标只记一次（评审 I-1）：同一请求首查已计过，回落重查失败
                    # 不再重复 +1，否则 403 率看板翻倍。
                else:
                    # 只降级「读」（查重探针用解析器凭据），不切换写身份：
                    # 读权限抖动不应改写提单归属（评审 I-3）。写仍用调用者凭据；
                    # 若写也被上游 403，下方建单链有自己的回落与 identity_fallback 标注。
                    _dedup_err = None
                    _dedup_code = 0
                    log.info(f"create_task: dedup 403 retried with resolver credential "
                             f"(read-only degradation, write identity stays caller) repo={repo_key}")
        if _dedup_err is None:
            pass  # 403 回落成功：跳过 #4450 状态码分流，继续建单
        elif is_auth_error_exc(_dedup_err) and _using_user_token:
            # 评审 I-2/I-3：查重腿与建单腿同一口径——所有平台统一走注册表刷新
            # （gitcode/github 均已在 deps 注册），刷新出站离开事件循环。
            from src.domains.runtime.vcs.human_token import refresh_user_token as _refresh_any
            _renewed = await asyncio.to_thread(_refresh_any, user, _provider)
            if _renewed:
                api_token = _renewed
                # 评审 I-1：刷新得到的是调用者新凭据 → 归属标记同步切回 caller
                _token_from_user_fallback = True
                _resolver_source = "caller"
                try:
                    issue_num = await asyncio.to_thread(
                        _find_open_issue_by_title, api_token, owner, rname, body.title.strip(),
                        provider=_provider, timeout=DEDUP_UPSTREAM_TIMEOUT)
                except RuntimeError as _dedup_err2:
                    _dedup_err = _dedup_err2
                else:
                    _dedup_err = None
            if _dedup_err is not None:
                # 评审 B-1：用户凭据确认失效（刷新失败或重试仍 401）→ 401 重授权。
                # 必须按协议带 provider 并按平台给文案：缺 provider 时前端把未知平台
                # 归一为 gitcode，GitHub 用户会被导向 GitCode 授权页（Issue #3563）。
                from src.api.oauth_token import reauth_required_detail
                from src.domains.runtime.vcs.token_error import user_token_invalid_msg
                _detail = reauth_required_detail(_provider)
                _detail["message"] = f"查重失败，{user_token_invalid_msg(_provider)}"
                _detail["idempotency_key"] = _idempotency_key
                raise HTTPException(status_code=401, detail=_detail)
        elif is_auth_error_exc(_dedup_err):
            # bot 来源 401（rc/global bot token 失效）→ bot-token 文案 + 分层码，
            # 不触发用户 token 刷新与 OAuth 跳转（Issue #3427 复审 Spec-1）。
            # 状态码与 credential_errors 映射对齐：TOKEN_REJECTED_UPSTREAM → 401。
            # Issue #4450: 不再回吐上游原文（`: {str(_dedup_err)[:200]}` 删除），
            # 原文已落上方 log.warning；补 trace_id 供排查。
            raise HTTPException(status_code=401, detail={"code": 401,
                                                          "error_code": "TOKEN_REJECTED_UPSTREAM",
                                                          "message": f"查重失败，{BOT_TOKEN_INVALID_MSG}",
                                                          "trace_id": _trace_id,
                                                          "idempotency_key": _idempotency_key})
        elif _dedup_code == 403:
            # Issue #4450 Spec-1: 上游 403 = Token 权限不足/非成员（GitCode
            # `Unauthorized access` 的凭据语义），不再折叠 502 误导调用方盲重试。
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        elif _dedup_code == 429:
            # Issue #4450 Spec-1: 上游限流 → 429 + Retry-After（重试有解，
            # 与 502「网关故障」语义区分，避免调用方立即盲重试放大限流）。
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        elif _dedup_is_degradable(_dedup_code):
            # Issue #4450 Spec-3: 无码（超时/网络）或上游 5xx → 一次退避重试；
            # 仍失败 → 降级建单（dedup_skipped=true）+ 后台补查重兜底——
            # 查重是读、建单是写，上游抖动不得硬阻断写入口（此前 30s 后重试仍 502）。
            _backoff = _dedup_retry_backoff_sec()
            if _backoff > 0:
                await asyncio.sleep(_backoff)
                try:
                    issue_num = await asyncio.to_thread(
                        _find_open_issue_by_title, api_token, owner, rname, body.title.strip(),
                        provider=_provider, timeout=DEDUP_UPSTREAM_TIMEOUT)
                except RuntimeError as _dedup_err2:
                    _dedup_code2 = _dedup_upstream_status(_dedup_err2)
                    _observe_dedup_fail(_dedup_code2)
                    log.warning(f"create_task: dedup retry failed (repo={repo_key}, "
                                f"upstream_status={_dedup_code2 or 'nocode'}): {_dedup_err2}")
                    if not _dedup_is_degradable(_dedup_code2):
                        # 重试命中确定性错误（401/403/429/404/其它 4xx）→ 按语义
                        # 码拦截（凭据/权限问题不会自愈，不得降级放行继续建单）
                        raise _dedup_hard_error_for(_dedup_code2, provider=_provider,
                                                    using_user_token=_using_user_token,
                                                    trace_id=_trace_id,
                                                    idempotency_key=_idempotency_key)
                    _dedup_skipped = True
                    _dedup_skip_reason = _dedup_skip_reason_for(_dedup_code2)
                # 重试成功：命中同名 → 下方 409 分支；无同名 → 正常建单（不降级）
            else:
                _dedup_skipped = True
                _dedup_skip_reason = _dedup_skip_reason_for(_dedup_code)
            if _dedup_skipped:
                issue_num = None
                log.warning(f"create_task: dedup degraded (dedup_skipped=true, "
                            f"reason={_dedup_skip_reason}) repo={repo_key} "
                            f"title={body.title.strip()[:80]} — proceed to create, "
                            f"background recheck scheduled (auto-close+linkback if duplicate)")
        elif _dedup_code == 404:
            # Issue #4450: 上游 404 = 仓库不存在或无权访问（#4169 读路径口径），
            # 语义化返回而非 502（网关故障会误导排查方向）。
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        else:
            # 其它 4xx：不猜归因，保留 502 网关语义，但不回吐上游原文（#4450 防泄露）
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
    created = False
    if issue_num is not None:
        raise HTTPException(status_code=409, detail={"code": 409,
                                                     "message": f"任务已存在（Issue #{issue_num}），请输入新的任务标题",
                                                     "issue_number": issue_num,
                                                     "idempotency_key": _idempotency_key})
    if issue_num is None:
        # Issue #649: 显式 assignee + GitCode → 上游创建前预校验成员资格；
        # 非成员直接给出「非成员」语义错误（含 trace_id），不再无谓打上游 403 再误报。
        # （_trace_id 已上移到查重之前生成——查重错误响应也要携带，Issue #4450）
        if (not _is_github) and assignee:
            # Issue #3349：该预校验是一次同步 VCS 调用，卸载到线程，不占事件循环。
            _member_state = await asyncio.to_thread(
                _gitcode_assignee_member_check, api_token, owner, rname, assignee)
            if _member_state == "not_member":
                raise HTTPException(status_code=403, detail={
                    "code": 403,
                    "message": f"创建 Issue 失败：assignee {assignee} 不是仓库 {owner}/{rname} 的成员，"
                               f"无法被指派。可不传 assignee（留空由仓库方分派），或改填该仓库成员。",
                    "trace_id": _trace_id,
                    "upstream_detail": f"member precheck: collaborator permission lookup returned 404 "
                                       f"for assignee '{assignee}' on {owner}/{rname}",
                })
        # Issue #1245: 建单前场景可用性预校验（查重 + assignee 预校验之后、GitCode 建单之前）。
        # 静态只读校验，不通过返回 400 + problems[] + trace_id；此时尚未产生任何 VCS/DB 副作用。
        # 显式场景直接校验；智能推荐（vod-auto）/留空时回落到仓库默认场景一并校验，
        # 与后续写入 issue 的 scene_id 口径一致，避免默认/推荐路径产生死单。
        _scene_for_precheck = body.scene_id if (body.scene_id and body.scene_id != "vod-auto") else ""
        # 兜底场景在本请求预校验与写入两处口径一致，只需读一次（配置在请求内不变）。
        _default_fallback_scene = None
        _default_switch_on = False
        # 显式选择的场景严格拦单；以下回落的（仓库 dev_scene / 内置 default）
        # 只告警不拦——用户没有修复入口，拦了也只会得到无法处理的错误。
        # （3576aaa 语义；此段曾在 to_thread 改造提交中被误删，QA A14 判 BLOCKED）
        _scene_is_explicit = bool(_scene_for_precheck)
        if not _scene_for_precheck:
            # 开关开启时必须命中兜底场景；开关关闭时走智能推荐（不再用仓库
            # dev_scene 作隐式默认）。两条路径若最终没有可用场景，一律直接报错，
            # 不再回退到其他场景/智能推荐空转。
            try:
                from src.domains.mgmt.public import (  # 跨域走 owner public
                    get_default_fallback_scene, get_scene_recommend_config)
                _rcfg = get_scene_recommend_config(repo_key) or {}
                _default_switch_on = bool(_rcfg.get("use_fallback_as_default"))
                if _default_switch_on:
                    _default_fallback_scene = get_default_fallback_scene(repo_key)
                    if not _default_fallback_scene:
                        raise HTTPException(status_code=400, detail={
                            "code": 400,
                            "message": ("仓库已开启默认场景开关，但兜底场景为空或已失效；"
                                        "请先在仓库「智能推荐规则」中配置有效的兜底场景，"
                                        "或显式选择场景后再建单。"),
                            "reason_code": "fallback_scene_unavailable",
                            "trace_id": _trace_id,
                        })
                    _scene_for_precheck = _default_fallback_scene
                else:
                    # 开关关闭：走智能推荐，不取 dev_scene；仓库零场景时下面直接报错。
                    _scene_for_precheck = ""
                if not _scene_for_precheck:
                    from src.domains.mgmt.pipeline_config import get_scenes
                    if not get_scenes(repo_key=repo_key):
                        raise HTTPException(status_code=400, detail={
                            "code": 400,
                            "message": ("仓库当前没有任何可用场景，已阻止建单；"
                                        "请先配置场景，或显式选择场景后再试。"),
                            "reason_code": "no_available_scene",
                            "trace_id": _trace_id,
                        })
            except HTTPException:
                raise
            except Exception as _rs_err:
                log.warning(f"create_task: scene availability check failed: {_rs_err}")
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"仓库场景配置读取失败，已阻止建单：{_rs_err}",
                    "reason_code": "scene_config_unavailable",
                    "trace_id": _trace_id,
                })
        # 内部字段只允许组织下派内部身份使用；外部用户即使传了也不能绕过 SRE 预检查。
        _skip_terminal_sre = bool(body.skip_terminal_sre) and is_internal(user)
        _precheck_skip_sre = bool(
            getattr(body, "precheck_skip_terminal_sre", False)) and is_internal(user)
        if _scene_for_precheck:
            from src.domains.runtime.scene_precheck import precheck_scene, summarize_problems
            # 显式选择的场景严格拦单；以下回落的只告警不拦——用户没有修复入口
            # （3576aaa 语义；此段曾在 to_thread 改造时被误删，QA A14 判 BLOCKED）
            _precheck = precheck_scene(_scene_for_precheck, repo_key, user,
                                       explicit=_scene_is_explicit,
                                       skip_terminal_sre=(
                                           _skip_terminal_sre or _precheck_skip_sre))
            if not _precheck.get("ok"):
                _pc_problems = _precheck.get("problems") or []
                _pc_summary = summarize_problems(_pc_problems)
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"所选场景当前不可执行，已阻止建单：{_pc_summary}",
                    "problems": _pc_problems,
                    "trace_id": _precheck.get("trace_id") or _trace_id,
                })
        # Issue #6092 B：任务类型前缀 → 必要节点链约束路由。
        # 显式 scene_id 缺必要节点时明确拒绝并给出满足链路的候选场景；自动路由
        # （vod-auto/仓库默认）由下方场景选择阶段改派到满足链路的场景。
        _route_info: dict = {}
        try:
            from src.domains.runtime.task_type_routing import (
                check_scene_for_task, matching_scenes_for_task,
            )
            _task_route_check = check_scene_for_task(
                body.title.strip(), _scene_for_precheck, repo_key)
            _route_info = dict(_task_route_check)
            if (_scene_is_explicit and _task_route_check.get("prefix")
                    and not _task_route_check.get("ok")):
                _suggest = matching_scenes_for_task(
                    body.title.strip(), repo_key, _scene_for_precheck)
                # Issue #6583：显式场景不满足节点链不得只回 400，落显式审计（含阶段与原因）。
                try:
                    from src.domains.runtime.event_store import append_skipped_event
                    from src.domains.runtime.pipeline.dispatch_closure import (
                        must_emit_failed)
                    _dec = _task_route_check.get("decision") or {}
                    if must_emit_failed(_dec):
                        append_skipped_event(
                            repo_key, "issue_created", "task_type_scene_mismatch",
                            detail=(f"phase={_dec.get('phase') or 'node_check'} "
                                    f"prefix={_task_route_check.get('prefix')} "
                                    f"required={_task_route_check.get('required')} "
                                    f"missing={_task_route_check.get('missing')} "
                                    f"scene={_scene_for_precheck or '-'}"))
                except Exception as _audit_err:  # noqa: BLE001 - 审计失败不阻断拒绝
                    log.warning(f"create_task: scene mismatch audit failed: {_audit_err}")
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "task_type_scene_mismatch",
                    "message": (
                        f"任务类型 [{_task_route_check.get('prefix')}] 要求场景包含节点 "
                        f"{', '.join(_task_route_check.get('required') or [])}，"
                        f"所选场景缺少 {', '.join(_task_route_check.get('missing') or [])}；"
                        "请改选满足节点链的场景，或显式指定 scene_id。"),
                    "task_prefix": _task_route_check.get("prefix", ""),
                    "required_nodes": _task_route_check.get("required", []),
                    "missing_nodes": _task_route_check.get("missing", []),
                    "suggested_scenes": _suggest,
                    "trace_id": _trace_id,
                })
        except HTTPException:
            raise
        except Exception as _tr_err:  # noqa: BLE001 - 只读约束失败不阻断建单
            log.warning(f"create_task: task-type routing check failed: {_tr_err}")
        # 拼接 Task Center 上传的附件到 issue body（Issue #648：拼装逻辑抽为可复用函数）
        _desc_with_attach = (body.description or "").strip()
        _pending_attachments = _attach_list(owner, rname, "pending")
        _attach_md = _attachments_markdown_block(_pending_attachments)
        if _attach_md:
            _desc_with_attach += _attach_md
        # Issue #343 问题十一修复: 捕获建单 API 403/422，转成友好报错而非 500

        async def _reconcile_or_504() -> dict:
            # Issue #3349：超时/放弃 ≠ 一定没建成。先做一次有界对账探针：
            # 命中 → 视作建成并继续正常建档（不重复建单）；探不到 → 504 + 幂等键。
            # 首次建单与 401 刷新后的建单重试共用本路径，超时语义保持一致。
            _reconciled_num = await _reconcile_created_issue(
                api_token, owner, rname, body.title.strip(), provider=_provider)
            if _reconciled_num is not None:
                log.info(f"create_task: upstream timeout but issue #{_reconciled_num} exists "
                         f"(reconciled) repo={repo_key} title={body.title.strip()[:80]}")
                return {"number": _reconciled_num, "reconciled": True}
            if _external_sync_enabled():
                # Issue #6336（reland #3561）：外部建单超时且对账不到 → 平台先落库，
                # 返回预分配 issue_number，GitCode Issue 改由后台异步补挂（不阻断建单）。
                _cred_identity = "service" if _preauth_token else "caller"
                log.warning(f"create_task: upstream create timeout, degrade to external_sync "
                            f"(preassigned) repo={repo_key} title={body.title.strip()[:80]}")
                return _begin_external_sync_degrade(
                    repo_key=repo_key, provider=_provider, owner=owner, repo=rname,
                    title=body.title.strip(), body_text=_desc_with_attach,
                    assignee=assignee, creator=_creator_login,
                    scene_id=(body.scene_id if body.scene_id != "vod-auto" else ""),
                    scene_name=str(getattr(body, "scene_name", "") or ""),
                    idempotency_key=_idempotency_key, trace_id=_trace_id,
                    credential_identity=_cred_identity, identity_fallback=_fell_back,
                    trigger_pipeline=bool(getattr(body, "trigger_pipeline", True)))
            raise HTTPException(status_code=504, detail={
                "code": 504,
                "error": "upstream_timeout",
                "message": f"创建 Issue 超时（{CREATE_UPSTREAM_TIMEOUT}s 内上游未返回），结果未知；"
                           f"可用同一标题重试：重试会先按标题查重，若上游已建成将返回 409（含 issue_number），"
                           f"不会重复建单。",
                "retryable": True,
                "idempotency_key": _idempotency_key,
                "trace_id": _trace_id,
                "verify_hint": f"可先 GET /api/issues/{owner}/{rname}?q={body.title.strip()} "
                               f"确认上游是否已建成，再决定是否重试",
            })

        try:
            # D35/S55：统一建单入口（卡驱动；gitee 自动正确，存量平台内置卡对齐）
            # Issue #3349：建单 POST 卸载到工作线程 + 请求级放弃阈值（25s），
            # 避免上游饱和时请求在网关排队到 upstream timeout（502）。
            resp = await _run_upstream(
                _create_issue_unified, api_token, _provider, owner, rname,
                body.title.strip(), _desc_with_attach, assignee=assignee,
                priority=body.priority, issue_type=body.issue_type,
                abandon_after=CREATE_UPSTREAM_TIMEOUT)
        except Exception as _create_err:
            # Issue #3349：超时/放弃走有界对账探针：命中按建成返回；探不到 504 + 幂等键。
            if _is_upstream_timeout(_create_err):
                resp = await _reconcile_or_504()
                _create_err = None
            _err_msg = str(_create_err)
            # 从异常消息提取 HTTP code——统一走 token_error 双形态识别：
            # 既认 "failed (403): ..." 也认生产真实形态
            # "create issue failed: {'error': 'HTTP 403', 'status_code': 403, ...}"
            # （_create_issue_unified 把 VcsApiClient 的 dict 错误拼进异常文本）。
            # 此前只认括号形态，生产 401/403 全部落 _http_code=0 → 502（评审 B-1）。
            import re as _re
            from src.domains.runtime.vcs.token_error import extract_http_status_from_exc as _status_of
            _http_code = (_status_of(_create_err) if _create_err is not None else 0) or 0
            if _http_code == 401 and _using_user_token:
                # 评审 I-4：三条链统一走注册表刷新（deps 已注册 gitcode/github），
                # 不再「GitHub 直接 401、GitCode 才刷新」的两套口径。
                from src.domains.runtime.vcs.human_token import refresh_user_token as _refresh_any
                _renewed = await asyncio.to_thread(_refresh_any, user, _provider)
                if _renewed:
                    api_token = _renewed
                    # 评审 I-1：刷新拿到的是调用者新凭据 → 归属标记同步切回 caller
                    _token_from_user_fallback = True
                    _resolver_source = "caller"
                    try:
                        resp = await _run_upstream(
                            _create_issue_unified, api_token, _provider, owner, rname,
                            body.title.strip(), _desc_with_attach,
                            assignee=assignee,
                            priority=body.priority, issue_type=body.issue_type,
                            abandon_after=CREATE_UPSTREAM_TIMEOUT)
                    except Exception as _create_err2:
                        # Issue #3349（QA 审查）：刷新后的建单重试超时与首次建单保持同一语义——
                        # 走有界对账探针（命中按建成返回；探不到 504 + 幂等键），
                        # 不再落入下方按错误码提取的 502 通用分支。
                        if _is_upstream_timeout(_create_err2):
                            resp = await _reconcile_or_504()
                            _create_err = None
                        else:
                            _create_err = _create_err2
                        _err_msg = str(_create_err2)
                        _http_code = _status_of(_create_err2) or 0
                    else:
                        # 刷新重试成功：交由下方统一「响应无 issue number」校验提取 number
                        _create_err = None
            if _create_err is None:
                pass  # 刷新重试成功，跳过异常分支
            elif _http_code == 403:
                # D107 后续（2026-11-26）：调用者本人凭据存在但无提单权限（403）时，
                # 用 #3427 单点解析器（仓库/平台 bot）重试一次——避免「原先 bot 能提、
                # 现在人提不了」的可用性回归。assignee 显式传入时不回落（403 往往是
                # 成员资格问题，换身份会掩盖真实原因，沿用下方 #523 分流文案）。
                _fb_retried = False
                if _token_from_user_fallback and not _preauth_token and not assignee:
                    _fb_token = ""
                    _fb = None
                    try:
                        from src.domains.mgmt.auth.credential_resolver import (
                            resolve_credential_detailed as _resolve_fb)
                        _fb = await asyncio.to_thread(_resolve_fb, repo_key, probe=False)
                        _fb_token = (_fb.token if (_fb and _fb.ok and _fb.token) else "")
                    except Exception as _fb_err:
                        log.warning(f"create_task: 403 fallback credential resolve failed: {_fb_err}")
                    if _fb_token and _fb_token != api_token:
                        api_token = _fb_token
                        _token_from_user_fallback = False
                        _using_user_token = False
                        # 归属按回落凭据的真实来源标注（rc/global/user），
                        # 不再硬编码为 repo_bot（评审 C-1）
                        _resolver_source = (getattr(_fb, "source", "") or "") if _fb else ""
                        _fell_back = True
                        # 评审 I-5：写身份从调用者改判到解析器凭据是审计事件，
                        # 除响应字段外必须留服务端日志（含 from/to 便于统计再归属规模）。
                        log.warning(f"create_task: write identity fallback caller -> "
                                    f"{(getattr(_fb, 'source', '') or 'unknown')} repo={repo_key} "
                                    f"title={body.title.strip()[:60]}")
                        try:
                            # 与首建/刷新腿同语义：请求级放弃阈值 + 超时对账（评审 I-2）。
                            resp = await _run_upstream(
                                _create_issue_unified, api_token, _provider, owner, rname,
                                body.title.strip(), _desc_with_attach, assignee=assignee,
                                priority=body.priority, issue_type=body.issue_type,
                                abandon_after=CREATE_UPSTREAM_TIMEOUT)
                        except Exception as _err_fb:
                            if _is_upstream_timeout(_err_fb):
                                resp = await _reconcile_or_504()
                                _create_err = None
                                _fb_retried = True
                            else:
                                _create_err = _err_fb
                                _err_msg = str(_err_fb)
                                _http_code = _status_of(_err_fb) or 0
                        else:
                            _create_err = None
                            _fb_retried = True
                if not _fb_retried:
                    from src.domains.runtime.vcs.token_error import BOT_TOKEN_INVALID_MSG
                    # 回落重试若以 401/422/其他状态失败，按重试的真实状态码分流；
                    # 否则会把 401 报成 403、把 5xx 报成 403（原文与码不一致）。
                    if _http_code == 401:
                        raise HTTPException(status_code=401, detail={
                            "code": 401,
                            "error_code": "TOKEN_REJECTED_UPSTREAM",
                            "message": f"创建 Issue 失败：{BOT_TOKEN_INVALID_MSG}",
                        })
                    if _http_code == 422:
                        raise HTTPException(status_code=422, detail={
                            "code": 422,
                            "message": f"创建 Issue 失败：参数错误: {_err_msg[:200]}",
                        })
                    if _http_code != 403:
                        # 评审 I-1：0（无状态码/连接类异常）必须走 502，
                        # 不能被下面的 403 分支吞成 403（原文与码不一致）。
                        raise HTTPException(status_code=502, detail={
                            "code": 502,
                            "message": f"创建 Issue 失败: {_err_msg[:200]}",
                        })
                    # Issue #523: 403 不再仅凭状态码断言 assignee 无效——提取上游响应正文（脱敏+截断）按语义分流
                    _up_403_parts = _re.split(r'\(403\):\s*', _err_msg, maxsplit=1)
                    _up_403 = _up_403_parts[1].strip() if len(_up_403_parts) > 1 else ''
                    # 基础脱敏：token/凭据类键值不回显
                    _up_403 = _re.sub(
                        r'(?i)(access_token|refresh_token|token|password|authorization|api[_-]?key|secret[_-]?key|ak|sk)[=:]\s*\S+',
                        r'\1=***', _up_403)[:200]
                    _up_403_low = _up_403.lower()
                    if 'prohibited for model repository and dataset repository' in _up_403_low:
                        # GitCode Space/模型仓/数据集仓能力限制 → 仓库类型不支持建单
                        raise HTTPException(status_code=403, detail={
                            "code": 403,
                            "message": "创建 Issue 失败：当前仓库类型（如 GitCode Space/模型仓/数据集仓）"
                                       "不支持创建 Issue，请改用普通代码仓发起协作"
                                       + (f"（上游响应: {_up_403}）" if _up_403 else "")
                        })
                    if _up_403 and any(kw in _up_403_low for kw in (
                            'user not found', 'user is not found', 'permission', 'forbidden',
                            'member', 'privilege', 'unauthorized', 'not authorized')):
                        # Issue #649: 上游 403 权限/成员类 → 归类为「非成员/无权指派」语义错误，
                        # 主文案指向真实原因（成员资格），不再误报「assignee 用户名无效」误导排查；
                        # trace_id + 上游脱敏原文作为辅助字段（detail，非主文案）保留可追溯。
                        if assignee:
                            raise HTTPException(status_code=403, detail={
                                "code": 403,
                                "message": f"创建 Issue 失败：无权指派 assignee（assignee={assignee}，"
                                           f"非仓库 {owner}/{rname} 成员或无指派权限）。"
                                           f"可不传 assignee（留空由仓库方分派）后重试。",
                                "trace_id": _trace_id,
                                "upstream_detail": _up_403,
                            })
                        # assignee 为空的权限类 403（创建者自身无权限等）→ 通用提示附上游脱敏正文
                        raise HTTPException(status_code=403, detail={
                            "code": 403,
                            "message": f"创建 Issue 失败（上游 403）: {_up_403}"
                        })
                    # 无法识别的 403 → 通用提示附上游脱敏正文，不猜测归因
                    # 评审 I-2：生产 dict 形态没有 "(403):" 标记 → _up_403 为空，
                    # 兜底文本必须过脱敏（剥离内部端点/凭据键值）再回吐。
                    from src.api.oauth_token import sanitize_upstream_error as _sanitize
                    _detail_403 = _up_403 or _sanitize(_err_msg)[:200]
                    raise HTTPException(status_code=403, detail={
                        "code": 403,
                        "message": f"创建 Issue 失败（上游 403）: {_detail_403}"
                    })

            elif _http_code == 422:
                raise HTTPException(status_code=422, detail={
                    "code": 422,
                    "message": f"创建 Issue 失败：参数错误: {_err_msg[:200]}"
                })
            elif _http_code == 401:
                # Issue #345: 区分用户 token / bot token 两套 401 提示
                if _using_user_token:
                    from src.domains.runtime.vcs.token_error import GITCODE_USER_TOKEN_INVALID_MSG
                    if _is_github:
                        # GitHub 无 GitCode OAuth 授权页：给重新绑定文案，不带 action
                        raise HTTPException(status_code=401, detail={
                            "code": 401,
                            "error_code": "TOKEN_REJECTED_UPSTREAM",
                            "message": "创建 Issue 失败：GitHub 用户凭据已被上游拒绝（401，已失效或被吊销），"
                                       "请重新绑定 GitHub 账号或改用仓库 Bot Token 后重试",
                        })
                    # 用户凭据 401 且刷新失败（非 GitHub）→ 401 重授权。
                    # 评审 B-1：带 provider 并按平台给文案（gitee/gitlab 不得被当 gitcode）。
                    from src.api.oauth_token import reauth_required_detail
                    from src.domains.runtime.vcs.token_error import user_token_invalid_msg
                    _d = reauth_required_detail(_provider)
                    _d["message"] = f"创建 Issue 失败：{user_token_invalid_msg(_provider)}"
                    raise HTTPException(status_code=401, detail=_d)
                from src.domains.runtime.vcs.token_error import BOT_TOKEN_INVALID_MSG
                # 状态码与 credential_errors 映射对齐：TOKEN_REJECTED_UPSTREAM → 401
                # （bot 401 与用户 401 同码不同文案，不再套 502）。
                raise HTTPException(status_code=401, detail={
                    "code": 401,
                    "error_code": "TOKEN_REJECTED_UPSTREAM",
                    "message": f"创建 Issue 失败：{BOT_TOKEN_INVALID_MSG}",
                })
            else:
                raise HTTPException(status_code=502, detail={
                    "code": 502,
                    "message": f"创建 Issue 失败: {_err_msg[:200]}"
                })
        # Issue #6336：外部建单超时降级为「平台先落库 + 预分配号」的响应，直接返回，
        # 不走后续「响应无 issue number」校验（预分配号不是上游 number）。
        if isinstance(resp, dict) and resp.get("external_sync"):
            return resp
        n = None
        if isinstance(resp, dict):
            n = resp.get("number") or resp.get("iid") or resp.get("id")
        if not n:
            raise HTTPException(status_code=502, detail={"code": 502,
                                                         "message": f"创建 Issue 失败（响应无 issue number）: {str(resp)[:200]}"})
        # S70：gitee 等平台 issue ident 为字符串（"IKSZ3I"），int() 强转必炸——
        # 保持平台原生形态（_native_issue_number：数字串→int，其余原样）。
        from src.domains.runtime.vcs.api_client import _native_issue_number
        issue_num = _native_issue_number(n)
        # Issue #7088：字段是否真的落地只能以回读为准（上游对不支持的字段可能
        # 200 静默忽略）。先算出不一致，等台账入账/建档之后再抛 422——已建单
        # 不能脱离台账与建档，否则重试有重复建单风险。
        _field_not_applied = None
        if body.priority is not None or body.issue_type:
            from src.domains.runtime.vcs.issue_create_fields import (
                classify_issue_create_readback, issue_field_not_applied_detail)
            from src.domains.runtime.vcs.api_client import VcsApiClient as _VcsRb
            _rb: dict | None = None
            try:
                _rb = await asyncio.to_thread(
                    _VcsRb(_provider, api_token, owner, rname).get_issue, issue_num)
            except Exception as _rb_err:
                log.warning(f"create_task: issue field readback unavailable "
                            f"{owner}/{rname}#{issue_num}: {_rb_err}")
            else:
                _field_not_applied, _rb_unavailable = classify_issue_create_readback(
                    _rb, body.priority, body.issue_type)
                if _rb_unavailable:
                    log.warning(f"create_task: issue field readback unavailable "
                                f"{owner}/{rname}#{issue_num}")
        # Issue #453 代发台账（写点6/7，前端建单入口）：入账
        try:
            from src.kernel.outbound_ledger import record_outbound, content_hash_md5
            from src.kernel.repo_key import parse_repo_key
            _prov, _, _ = parse_repo_key(repo_key)
            record_outbound(_prov, repo_key, "issue", str(issue_num), issue_number=str(issue_num),
                            content_hash=content_hash_md5(_desc_with_attach))
        except Exception as _le:
            log.warning(f"outbound_ledger record (create issue) failed: {_le}")
        created = True
        # Issue #6715：号一落地先写 no-dispatch，避免 VCS 回声在后续建档/附件处理前抢跑。
        _no_dispatch = not bool(getattr(body, "trigger_pipeline", True))
        if _no_dispatch:
            persist_issue_no_dispatch(repo_key, issue_num, assignee=assignee,
                                      title=body.title.strip(),
                                      description=body.description or "",
                                      creator=_creator_login)
        # Issue #7088：台账/建档已落地，此时才抛回读不一致，已建单可按号对账。
        if _field_not_applied:
            try:
                from src.kernel.repo_key import to_repo_key, um_column_for_repo
                from src.domains.runtime.public import ensure_issue_card
                ensure_issue_card(
                    to_repo_key(repo_key), str(issue_num), assignee or "",
                    um_column_for_repo(repo_key),
                    title=body.title.strip(), description=body.description or "",
                    creator=_creator_login)
            except Exception as _card_err:
                log.warning(f"create_task: issue card ensure on field mismatch failed "
                            f"{repo_key}#{issue_num}: {_card_err}")
            raise HTTPException(
                status_code=422,
                detail=issue_field_not_applied_detail(issue_num, _field_not_applied))
        # Issue #3250：把新标题写回查重索引，批量造单后续不必再翻页
        try:
            from src.domains.runtime.vcs.api_client import remember_open_issue_title
            remember_open_issue_title(_provider, owner, rname, body.title.strip(), issue_num)
        except Exception:
            pass
        # 附件从 pending 迁移到实际 issue_number（OBS: copy + delete old; 本地: rename）
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        _pending_atts = _attach_list(owner, rname, "pending")
        if _pending_atts:
            for _att in _pending_atts:
                _fname = _att["filename"]
                if _storage:
                    # OBS: read pending → save to issue_number → delete pending
                    _old_key = _attach_obs_key(owner, rname, "pending", _fname)
                    _new_key = _attach_obs_key(owner, rname, str(issue_num), _fname)
                    _data = _storage.read_bytes(_old_key)
                    if _data:
                        _storage.save_bytes(_new_key, _data)
                        _storage.delete_object(_old_key)
                else:
                    # 本地: move file
                    _old_path = os.path.join(_attach_base_dir(owner, rname, "pending"), _fname)
                    _new_dir = _attach_base_dir(owner, rname, str(issue_num))
                    os.makedirs(_new_dir, exist_ok=True)
                    try:
                        os.rename(_old_path, os.path.join(_new_dir, _fname))
                    except Exception as _e:
                        log.warning(f"attachment file rename failed: {_e}")
            # Issue #5347：迁移完成后把正文里的 pending/ 链接回写为正式归档路径。
            # 正文链接与列表接口统一经 _attach_url 生成，避免「文件已归档、正文仍指 pending」404。
            try:
                _archived_atts = _attach_list(owner, rname, str(issue_num),
                                                expires=_ATTACH_SYNC_URL_EXPIRES)
                if _archived_atts:
                    _new_body = ((body.description or "").strip()
                                 + _attachments_markdown_block(_archived_atts))
                    from src.domains.runtime.vcs.api_client import VcsApiClient
                    _vcs = VcsApiClient(_provider, api_token, owner, rname)
                    # Issue #3349：VCS PATCH 是同步阻塞调用，卸载到工作线程，
                    # 禁止在 async 路由内直接同步出站（与 :5491 多任务标记同口径）。
                    await asyncio.to_thread(
                        _vcs.update_issue_body, _native_issue_number(issue_num),
                        _new_body, title=body.title.strip())
                    log.info(f"attachment body links rewritten: {owner}/{rname}/#{issue_num} "
                             f"({len(_archived_atts)} attachments)")
            except Exception as _e:
                log.warning(f"attachment body link rewrite failed {owner}/{rname}/#{issue_num}: {_e}")
    # Issue #4450：查重降级建单 → 后台补查重（延迟后跑一次 exclude VCS 探针；
    # 确认与既有单重复 → 自动关单 + 回链原单，未命中则降级建单就此成立）
    if _dedup_skipped and created:
        _schedule_post_create_dedup_recheck(api_token, _provider, owner, rname,
                                            body.title.strip(), issue_num,
                                            trace_id=_trace_id)
    # 2) 场景选择：用户选了具体场景 → 写入 scene_id（issue_opened 读到有值则跳过推荐）
    #    选智能推荐（vod-auto）或留空 → 开关关闭时保持空 → issue_opened 走智能推荐；
    #    开关开启时才写入已校验的兜底场景（不再用 dev_scene 作隐式默认）。
    _scene_written = ""
    _scene_to_write = ""
    try:
        from src.api.session_store import set_issue_scene
        from src.domains.runtime.engine.engine_select import _repo_user_id
        _scene_to_write = ""
        _scene_written = ""
        if body.scene_id and body.scene_id != "vod-auto":
            _scene_to_write = body.scene_id
            _route_info["mode"] = "explicit"
        else:
            # 无显式场景 → 开关开启时只使用已校验的兜底场景（写入口径与预校验一致）；
            # 开关关闭时保持空，由 issue_opened 走智能推荐（不再写 dev_scene）。
            # 预校验已保证：开关开启且兜底为空/失效、或仓库没有任何场景时不会到这里。
            if _default_switch_on:
                _scene_to_write = _default_fallback_scene or ""
                if _scene_to_write:
                    _route_info["mode"] = "fallback_default"
            # Issue #6092 B：任务类型前缀约束 → 默认场景不满足节点链时改派到
            # 满足链路的场景（不废弃单据；显式场景已在建单前被严格校验）。
            if _route_info.get("prefix"):
                try:
                    from src.domains.runtime.task_type_routing import select_scene_for_task
                    _sel = select_scene_for_task(
                        body.title.strip(), repo_key, _scene_to_write)
                    _route_info["mode"] = _sel.get("mode") or "preferred"
                    _route_info["matched_scenes"] = _sel.get("matched") or []
                    if _sel.get("mode") == "auto_routed" and _sel.get("scene_id"):
                        log.info(f"create_task: task-type [{_route_info.get('prefix')}] "
                                 f"auto-route scene {_scene_to_write or '-'} -> {_sel['scene_id']}")
                        _route_info["auto_routed_from"] = _scene_to_write or ""
                        _scene_to_write = _sel["scene_id"]
                    elif _sel.get("mode") == "no_match":
                        log.warning(f"create_task: task-type [{_route_info.get('prefix')}] "
                                    f"no scene contains nodes {_route_info.get('required')}; "
                                    f"keep scene {_scene_to_write or '-'} for recommender")
                        # Issue #6583：节点判定未命中不得静默返回，落显式审计（含原因与阶段）。
                        try:
                            from src.domains.runtime.event_store import append_skipped_event
                            _dec = _sel.get("decision") or {}
                            append_skipped_event(
                                repo_key, "issue_created", "task_type_no_matching_scene",
                                detail=(f"phase={_dec.get('phase') or 'scene_routing'} "
                                        f"prefix={_route_info.get('prefix')} "
                                        f"required={_route_info.get('required')} "
                                        f"scene={_scene_to_write or '-'}"))
                        except Exception as _audit_err:  # noqa: BLE001 - 审计失败不阻断建单
                            log.warning(f"create_task: no_match audit failed: {_audit_err}")
                except Exception as _trsel_err:  # noqa: BLE001
                    log.warning(f"create_task: task-type scene select failed: {_trsel_err}")
        if _scene_to_write:
            # Issue #343 问题十一修复: issue_creator 必须是 GitCode/GitHub 登录名（external_login），
            # 不能用平台名 user["username"]——_repo_user_id 查的是 unified_user_mapping.gitcode_user
            # Issue #4486: never persist 0 as the owner. Resolve by creator, then fall
            # back to the target scene owner; when nothing resolves pass None so the
            # stored value is preserved (empty for a new row) instead of becoming 0.
            # A 0 owner makes every dispatched task user_id=0 and a scope=user engine
            # can never claim it.
            from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
            scene_uid = resolve_scene_owner_uid(
                repo_key, _scene_to_write, candidates=(_creator_login,),
                preferred_uid=_repo_user_id(repo_key, issue_creator=_creator_login)) or None
            set_issue_scene(repo_key, f"#{issue_num}", _scene_to_write, scene_user_id=scene_uid)
            _scene_written = _scene_to_write
            log.info(f"create_task: scene={_scene_to_write} set for #{issue_num} uid={scene_uid or 'preserve'}"
                     + ("" if (body.scene_id and body.scene_id != "vod-auto") else " (repo default fallback)"))
        # Issue #5455: persist the opener-supplied scene name (no schema change) so
        # every read surface resolves the same operator override.
        if str(getattr(body, "scene_name", "") or "").strip():
            try:
                from src.api.session_store import set_operator_scene_name
                set_operator_scene_name(repo_key, f"#{issue_num}", body.scene_name)
            except Exception as _osn:
                log.warning(f"create_task: persist operator scene name failed: {_osn}")
    except Exception as _e:
        # log 为模块顶部导入（L17）。勿在此加局部 import log——except 内先引用
        # 后 import 会 UnboundLocalError 吞真实异常（D102-C 教训，曾实弹）。
        log.warning(f"create_task: set_issue_scene failed: {_e}")
    # 3) 自动检测多任务模式：根据场景的 issue skill 是否为 issue-multitask
    _auto_subtask_mode = 0
    if body.scene_id and body.scene_id != "vod-auto":
        try:
            from src.domains.mgmt.public import _query_scene_by_id  # 跨域走 owner public
            _scene_obj = _query_scene_by_id(body.scene_id, repo_key=repo_key)
            if _scene_obj:
                _nodes = _scene_obj.get("nodes", []) or []
                _issue_skill = next((n.get("skill", "") for n in _nodes if n.get("id") == "issue"), "")
                if _issue_skill == "issue-multitask":
                    _auto_subtask_mode = 1
                    log.info(f"Auto multi-task mode: scene={body.scene_id} issue skill=issue-multitask")
        except Exception as _e:
            log.warning(f"Auto multi-task detection failed: {_e}")

    # 4) 按既有流程幂等建档（同 issue 任务 id 复用）；org 归属由 ensure_issue_task 统一以仓库为准
    # Issue #6715：建单即持久化「不派发」意图，issue_opened 回声/派发入口据此跳过默认场景。
    _no_dispatch = not bool(getattr(body, "trigger_pipeline", True))
    task_id = ensure_issue_task(repo_key, issue_num, body.title.strip(), body.description or "", assignee=assignee,
                                subtask_mode=_auto_subtask_mode,
                                owner_user_id=str(user.get("id") or ""),
                                # Issue #3621：创建人身份落 created_by，供挂单后续首次触发复用
                                creator=_creator_login,
                                no_dispatch=_no_dispatch)
    if not task_id:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "任务建档失败"})
    _snap_id = str(getattr(body, "org_context_snapshot_id", "") or "")
    if _snap_id:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET org_context_snapshot_id=? "
                "WHERE repo_key=? AND issue_number=?",
                (_snap_id, repo_key, issue_num),
            )
            _rt_db.commit()
    # 5) 多任务模式（自动检测）→ Issue body 追加标记 + issue_state 标记
    if _auto_subtask_mode:
        try:
            from src.api.session_store import set_subtask_mode
            set_subtask_mode(repo_key, f"#{issue_num}", True)
        except Exception as _e:
            log.warning(f"create_task: set_subtask_mode failed: {_e}")
        try:
            _marker = "\n\n---\n[multi-task-mode] 本任务启用多任务模式，将由 Issue Agent 自动判断是否拆分为子任务执行。"
            # Issue #3349：PATCH 是同步 VCS 调用，卸载到工作线程（否则多任务模式建单同样阻塞事件循环）
            # A5/M-1（架构守护 PR #2854）：写链按平台卡分派，无平台名字面分支——
            # 有卡 → 卡驱动写链（按卡派生 form/JSON/description）；无卡且未知平台 → GitCode 历史写链；
            # 已知平台取卡失败 → 抛错（不回落到 GitCode 主机），由下方 WARNING 分支留痕。
            await asyncio.to_thread(
                _patch_issue_body_marker, api_token, _provider, owner, rname, issue_num,
                (body.description or "") + _marker, repo_key)
        except HTTPException:
            raise  # reauth_required 需要传递给前端
        except Exception as _e:
            log.warning(f"create_task: patch issue body for multi-task-mode failed: {_e}")

    # Issue #89: 同步触发 pipeline 事件，不依赖 webhook（webhook 异步可能丢事件）
    # 新建 Issue 时直接创建 issue_opened 事件 → VOD Agent 处理
    # 复用已有 Issue 时创建 a2a_event 事件 → issue Agent 处理
    # Issue #3621：trigger_pipeline=false 时只建单不触发流水线（stage=created 挂单）
    _trigger_pipeline = bool(getattr(body, "trigger_pipeline", True))
    # Issue #3621：trigger_pipeline=false 时只建单不触发流水线（stage=created 挂单）
    if created and not _trigger_pipeline:
        try:
            from src.api.session_store import set_issue_stage
            set_issue_stage(repo_key, f"#{issue_num}", "created", _STAGE_CREATED_OWNER,
                            assignee=assignee or "")
            log.info(f"create_task: pipeline skipped for #{issue_num} (trigger_pipeline=false)")
        except Exception as _e:
            log.warning(f"create_task: set created stage failed: {_e}")
    elif created:
        try:
            from src.api.session_store import set_issue_stage
            # 初始化 issue_state（vod 阶段）
            set_issue_stage(repo_key, f"#{issue_num}", "vod", "vod", assignee=assignee or "")
            # 同步触发 pipeline（不依赖 webhook，task_center 创建的事件直接入队）
            # run_pipeline 内部会调 append_event 存事件 + 路由 + 入队
            # 方案 D（duplicate-issue-opened-event-fix-design.md）：按平台发原生 payload，
            # 使补发事件与对应平台真实 webhook 形态一致（可读性/排查 + 去重指纹一致），
            # 不再对 GitCode 也发 GitHub 格式合成 payload 造成「GitHub 事件」误判。
            import json as _pipe_json
            # Issue #343/#649: pipeline 创建人 = 创建者 external_login（_creator_login），
            # 与 assignee 解耦——不传 assignee 时创建人字段仍正确，不再回填 assignee
            _assign = _creator_login or ""
            # D3（Issue #5302）：内部同步触发按平台卡构造载荷/事件头——不再用
            # 「GitHub vs 其余」二分（Gitee/GitLab 建单曾被记成 gitcode source）。
            _pipe_payload, _pipe_headers = _internal_issue_trigger_contract(
                _provider, owner, rname, issue_num, body.title.strip(), _assign)
            # Issue #453：建单直发同步触发——payload 为内部构造，非 webhook 回流。
            # 该 issue 已入台账（建单入账），台账检查会命中并拦掉这次触发；
            # _grape_internal_trigger 标记让读侧跳过台账判定（同步触发是我们自己要开工，
            # 与 webhook 回流去重语义相反）。
            # 审查 P0-1 修正：run_pipeline 调用移回 if/else 之外（两平台共用）——
            # 原版本误缩进进 else（GitCode）分支，GitHub 建单后不再同步触发流水线。
            _pipe_payload["_grape_internal_trigger"] = True
            from src.domains.runtime.pipeline.event_pipeline import run_pipeline
            # 扫雷⑩ S3：create_task_via_issue 是 async 处理器，run_pipeline 同步
            # 全量执行会阻塞事件循环（建单卡顿最重处）——to_thread 卸载到线程池，
            # 语义保持同步等待完成（结果仍写入日志/返回链路）。
            # Issue #2132 B1：预热知识缓存的时延预算——在预算内等缓存就绪（让本轮
            # run_pipeline 的 collect_knowledge_files 命中缓存、少打 OBS），超预算就把
            # 预热留在后台继续跑，建单返回不被对象存储读取拖住（预算 env
            # KNOWLEDGE_WARM_BUDGET_SEC，默认 0.8s；预热失败仅告警，不影响建单主流程）。
            import asyncio as _aio2132
            try:
                from src.domains.runtime.engine.service import warm_knowledge_cache
                _warm = _aio2132.ensure_future(
                    _aio2132.to_thread(warm_knowledge_cache, repo_key,
                                       agent_type="", issue_id=f"{issue_num}"))
                # 预算内等待；超时不取消任务（wait_for 的取消对 to_thread 只是丢弃等待，
                # 线程继续跑；显式 shield 语义更直白，避免未来 warm 变协程后被真取消）
                try:
                    await _aio2132.wait_for(_aio2132.shield(_warm), timeout=_knowledge_warm_budget())
                except _aio2132.TimeoutError:
                    log.info("create_task: knowledge warm exceeded budget, continuing in background")
                _knowledge_warm_tasks.add(_warm)
                _warm.add_done_callback(_knowledge_warm_tasks.discard)
            except Exception as _we:
                log.debug(f"create_task: knowledge warm skipped: {_we}")
            _pipe_result = await asyncio.to_thread(
                run_pipeline, _pipe_json.dumps(_pipe_payload).encode(), _pipe_headers,
                account=repo_key, repo_key_override=repo_key)
            log.info(f"create_task: triggered pipeline for #{issue_num}, seq={_pipe_result.get('seq', 0)}")
        except Exception as _e:
            log.warning(f"create_task: sync pipeline trigger failed: {_e}")
    # 归属可见化（D107 后续）：403 回落成功时实际写身份已从调用者切到
    # 仓库/平台 bot，响应显式标注，前端/审计不必再从日志反推。
    # 归属按真实凭据来源派生（评审 C-1）：
    #   caller = 调用者本人；rc→repo_bot；global→global_bot；
    #   user→host_user（托管仓路径 B 的宿主/托管者凭据，不是调用者）；
    #   bot_chain = 未能确认真实来源；service = 内部 preauth 调用。
    from src.domains.runtime.vcs.human_token import identity_label as _identity_of
    if _preauth_token:
        _cred_identity = "service"
    elif _token_from_user_fallback:
        _cred_identity = "caller"
    else:
        _cred_identity = _identity_of(_resolver_source)
    _identity_fallback = bool(_fell_back)
    # Issue #5455: resolve the card-visible scene name once at create time so the
    # create response matches subsequent card list/detail reads.
    try:
        from src.domains.runtime.scene_name_resolve import resolve_scene_name
        _create_scene_name, _create_scene_name_source = resolve_scene_name(
            _scene_to_write, repo_key=repo_key,
            operator_name=str(getattr(body, "scene_name", "") or ""))
    except Exception as _snre:
        log.debug(f"create_task: scene name resolve failed: {_snre}")
        _create_scene_name, _create_scene_name_source = "", "none"
    _resp = {"ok": True, "issue_id": task_id, "task_id": task_id,
             "issue_number": issue_num, "created": created,
             "assignee": assignee, "is_subtask_mode": _auto_subtask_mode,
             "scene_id": _scene_to_write,
             "scene_name": _create_scene_name,
             "scene_name_source": _create_scene_name_source,
             "credential_identity": _cred_identity,
             "identity_fallback": _identity_fallback,
             "trigger_pipeline": bool(_trigger_pipeline),
             "idempotency_key": _idempotency_key,
             "message": ("任务已创建（挂单，未触发流水线）" if (created and not _trigger_pipeline)
                         else ("任务已创建，Issue 已同步" if created else "任务已创建（复用已有 Issue）"))}
    # Issue #6092 B：建单响应回显实际路由场景 + 节点链 + 任务类型约束判定，
    # 调用方无需再从事件/详情反查「到底落到了哪个场景」。
    try:
        from src.domains.runtime.task_type_routing import route_echo
        _echo = route_echo(body.title.strip(), _scene_written, repo_key)
        _resp["scene_id"] = _echo.get("scene_id", "")
        _resp["node_chain"] = _echo.get("node_chain", [])
        _resp["routing"] = {
            "mode": (_route_info or {}).get("mode", "auto"),
            "task_prefix": _echo.get("task_prefix", ""),
            "required_nodes": _echo.get("required_nodes", []),
            "missing_nodes": _echo.get("missing_nodes", []),
            "constraint_ok": _echo.get("constraint_ok", True),
            "auto_routed_from": (_route_info or {}).get("auto_routed_from", ""),
        }
        if (_route_info or {}).get("matched_scenes"):
            _resp["routing"]["candidate_scenes"] = _route_info["matched_scenes"]
    except Exception as _echo_err:  # noqa: BLE001 - 回显失败不影响建单结果
        log.warning(f"create_task: route echo failed: {_echo_err}")
    # Issue #5290：终态同名单据放行后新建本轮单据，响应携带本轮可判读
    # issue_number + idempotency_key（调用方复用同一轮次标识，无需改标题加后缀）。
    # Issue #4450 Spec-3：降级建单的响应标记（dedup_skipped=true，验收 A2）
    if _dedup_skipped:
        _resp["dedup_skipped"] = True
        _resp["dedup_skip_reason"] = _dedup_skip_reason
        _resp["trace_id"] = _trace_id
        _resp["message"] += "（查重降级：上游查重暂不可用，已建单并安排后台补查重；如确认重复将自动关单并回链原单）"
    return _resp

_ATTACH_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}

# Issue #648：GitCode 同步评论是永久评论，不能写 7 天签名 URL（到期失效）；
# 同步时重新签发长效链接（10 年）作为永久可访问 URL 的过渡方案
_ATTACH_SYNC_URL_EXPIRES = 10 * 365 * 24 * 3600

_ATTACH_DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".xml", ".html"}

_ATTACH_CODE_EXTS = {".py", ".js", ".ts", ".java", ".go", ".rs", ".c", ".cpp", ".h", ".sh", ".sql", ".tf", ".dockerfile"}

_ATTACH_ARCHIVE_EXTS = {".zip", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".7z"}

_ATTACH_ALL_EXTS = _ATTACH_IMAGE_EXTS | _ATTACH_DOC_EXTS | _ATTACH_CODE_EXTS | _ATTACH_ARCHIVE_EXTS

_ATTACH_MAX_SIZE = (int(os.environ.get("ATTACH_MAX_SIZE_MB", "200")) * 1024 * 1024
                    )  # 单个附件上限：默认 200MB，可用 ATTACH_MAX_SIZE_MB 覆盖（需同步 nginx client_max_body_size）

def _attach_obs_key(owner: str, repo: str, issue_number, filename: str) -> str:
    """生成 OBS 对象键：{PREFIX}/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"""
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    return f"{prefix}/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"

def _attach_base_dir(owner: str, repo: str, issue_number) -> str:
    """附件本地存储目录（OBS 未启用时使用）：data/issue_attachments/{owner}/{repo}/{issue_number}/"""
    return os.path.join(WORKSPACE_DIR, "..", "data", "issue_attachments", owner, repo, str(issue_number))

# 数值五源（架构闸 §9）：来源=本项目既有基线（本人已验证）。base 75088438b4
# issues_center.py:5638/5697 既有 OBS 预签名口径同为 expires=7*24*3600（7 天签名有效期），
# 本常量沿用同一归档 URL 有效期；超期由正文渲染时重签兜底。
_ATTACH_URL_EXPIRES = 7 * 24 * 3600
_ATTACH_STORAGE_UNSET = object()


def _attach_url(owner: str, repo: str, issue_number, filename: str, *,
                expires: int = _ATTACH_URL_EXPIRES,
                storage=_ATTACH_STORAGE_UNSET) -> str:
    """附件 URL 唯一生成入口（Issue #5347：正文渲染与列表接口同源）。

    - OBS 启用：按统一对象键 ``{prefix}/issue_attachments/{owner}/{repo}/{issue_number}/{filename}``
      签发临时 URL；
    - 本地降级：``{browser_base}/static/issue_attachments/{owner}/{repo}/{issue_number}/{filename}``。

    正文 markdown、``_attach_save`` 返回值和附件列表都只能经本函数取 URL，
    禁止各自拼接路径（否则 pending/ 与归档目录口径会再次漂移）。
    """
    if storage is _ATTACH_STORAGE_UNSET:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
    if storage:
        key = _attach_obs_key(owner, repo, issue_number, filename)
        return storage.temporary_url(key, expires=expires)
    from src.domains.mgmt.public import get_browser_callback_url as _bcb
    _base_url = (_bcb() or "").rstrip("/")
    return f"{_base_url}/static/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"


def _attach_save(owner: str, repo: str, issue_number, filename: str, content: bytes) -> str:
    """保存附件。OBS 启用时上传到 OBS，否则写本地磁盘。返回可访问 URL。"""
    from src.domains.runtime.storage import get_storage
    storage = get_storage()
    if storage:
        key = _attach_obs_key(owner, repo, issue_number, filename)
        storage.save_bytes(key, content)
        url = _attach_url(owner, repo, issue_number, filename, storage=storage)
        log.info(f"Attachment saved to OBS: {key} ({len(content)} bytes)")
        return url
    # 本地降级
    attach_dir = _attach_base_dir(owner, repo, issue_number)
    os.makedirs(attach_dir, exist_ok=True)
    fpath = os.path.join(attach_dir, filename)
    with open(fpath, "wb") as f:
        f.write(content)
    return _attach_url(owner, repo, issue_number, filename, storage=None)

def _attach_delete(owner: str, repo: str, issue_number, filename: str) -> bool:
    """删除单个附件。OBS 启用时删 OBS 对象，否则删本地文件。"""
    from src.domains.runtime.storage import get_storage
    storage = get_storage()
    if storage:
        key = _attach_obs_key(owner, repo, issue_number, filename)
        return storage.delete_object(key)
    fpath = os.path.join(_attach_base_dir(owner, repo, issue_number), filename)
    if os.path.isfile(fpath):
        os.unlink(fpath)
        return True
    return False

def _attach_filename(rel: str) -> str:
    """前缀内相对 key → 附件文件名；目录占位（末段为空）返回空串。

    一条对象"算不算附件"只在这里判断：issue 级清单（`_attach_items`，前缀为
    ``.../{issue_number}/``）与仓库级聚合（routes 的 `_issue_attachments_batch`，
    前缀为 ``.../{owner}/{repo}/``）共用本判据，计数与清单条数因此不会漂移。
    """
    if not rel or rel.endswith("/"):
        return ""
    return rel.rsplit("/", 1)[-1]

def _attach_items(owner: str, repo: str, issue_number, *,
                  storage=_ATTACH_STORAGE_UNSET) -> list[dict]:
    """附件原始条目（不签发 URL）：清单与计数的唯一查询入口。

    过滤判据走 `_attach_filename`（OBS 目录占位不算），本地只认普通文件。
    `_attach_list` 与 `_attach_count` 都经本函数，计数恒等于清单条数（Issue #7033）。
    """
    if storage is _ATTACH_STORAGE_UNSET:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
    if storage:
        prefix_key = _attach_obs_key(owner, repo, issue_number, "")
        items, _ = storage.list_objects_with_meta(prefix_key)
        result = []
        for item in items:
            fname = _attach_filename(item["key"])
            if not fname:
                continue
            result.append({
                "filename": fname,
                "storage_key": item["key"],
                "size": item.get("size", 0),
                "local_path": "",
            })
        return result
    attach_dir = _attach_base_dir(owner, repo, issue_number)
    result = []
    if os.path.isdir(attach_dir):
        for fname in sorted(os.listdir(attach_dir)):
            fpath = os.path.join(attach_dir, fname)
            if not os.path.isfile(fpath):
                continue
            result.append({
                "filename": fname,
                "storage_key": "",
                "size": os.path.getsize(fpath),
                "local_path": fpath,
            })
    return result

def _attach_count(owner: str, repo: str, issue_number) -> int:
    """Issue #926：仅统计附件数量（分页列表瘦身）。

    复用 _attach_items：跳过 URL 预签名与元数据 dict 构造，但与清单同过滤条件。
    """
    return len(_attach_items(owner, repo, issue_number))

def _attach_issue_dirs(issue_number) -> list[str]:
    """某 issue 的附件目录集合（清单与计数的单一口径）。

    建单时 pending 附件已迁移到 issue 目录（见建单迁移流程），已建单只看本单
    目录——共享的 pending 目录不属于任何已建单，计入会把待归档附件算进本单。
    """
    return [str(issue_number)] if issue_number else ["pending"]

def _attach_expires_at(expires: int) -> str:
    """附件签名 URL 过期时刻（UTC ISO8601）；expires<=0 视为永久链接 → 空串。

    Issue #4555：派发清单补 ``expires_at``（与 #1996 同源口径），prompt URL 兜底
    文案据此注明有效期，超期提示重新调用附件接口刷新。
    """
    if not expires or int(expires) <= 0:
        return ""
    from datetime import datetime as _dt, timedelta, timezone as _tz
    return (_dt.now(_tz.utc) + timedelta(seconds=int(expires))).isoformat()


def _attach_list(owner: str, repo: str, issue_number, *,
                 expires: int = _ATTACH_URL_EXPIRES,
                 materialize_meta: bool = False) -> list[dict]:
    """列出附件。返回 [{filename, url, size, is_image, expires_at}]。

    ``expires`` 仅作用于 OBS 签名 URL：列表/上传用 7 天，Issue 正文永久链接用
    ``_ATTACH_SYNC_URL_EXPIRES``（与 VCS 评论同步口径一致）。

    Issue #4555：``expires_at`` 为该签名 URL 的过期时刻（UTC ISO8601，本地永久
    链接为空串）。``materialize_meta=True``（仅派发物化链路内部使用）时额外返回
    ``storage_key``/``local_path`` 供 worker/direct 优先走存储直连或同机本地复制；
    默认 False 不暴露服务端对象键/磁盘路径给 API 响应。
    """
    from src.domains.runtime.storage import get_storage
    storage = get_storage()
    _expires_at = _attach_expires_at(expires) if storage else ""
    result = []
    for item in _attach_items(owner, repo, issue_number, storage=storage):
        fname = item["filename"]
        ext = os.path.splitext(fname)[1].lower()
        result.append({
            "filename": fname,
            "url": _attach_url(owner, repo, issue_number, fname,
                               expires=expires, storage=storage),
            "size": item["size"],
            "is_image": ext in _ATTACH_IMAGE_EXTS,
            "expires_at": _expires_at,
        })
        if materialize_meta:
            result[-1]["storage_key"] = item["storage_key"]
            result[-1]["local_path"] = item["local_path"]
    return result


def collect_task_attachments(repo_key: str, issue_id, agent_type: str) -> list[dict]:
    """Issue #4555：按角色采集任务附件清单（派发 + worker/direct 回退的唯一实现）。

    仅对会消费附件的角色（vod/issue/coding）采集；repo/issue 缺失或 ``_attach_list``
    异常一律降级空清单，不阻断主链路。角色门控由本函数统一承担，调用方无需重复判断，
    避免 service/agent/event_pipeline 三处口径漂移。
    """
    if (agent_type or "") not in ("vod", "issue", "coding"):
        return []
    num = str(issue_id or "").lstrip("#").strip()
    if not num or not repo_key:
        return []
    try:
        from src.kernel.repo_key import split_owner_repo
        owner, rname = split_owner_repo(repo_key)
        if not owner or not rname:
            return []
        return _attach_list(owner, rname, num, materialize_meta=True) or []
    except Exception as e:  # noqa: BLE001 - 附件清单失败降级空，不阻断派发
        log.warning(f"collect_task_attachments failed repo={repo_key} "
                    f"issue={issue_id} agent={agent_type}: {e}")
        return []


_ATTACH_HTTP_URL_RE = re.compile(r"https?://[^\s)\]<>\"']+")
_ATTACH_PATH_PENDING_RE = re.compile(
    r"/issue_attachments/(?P<owner>[^/\s)\]?#]+)/(?P<repo>[^/\s)\]?#]+)/pending/"
    r"(?P<fname>[^/\s)\]?#]+)")
_ATTACH_PATH_REL_PENDING_RE = re.compile(
    r"/static/issue_attachments/(?P<owner>[^/\s)\]?#]+)/(?P<repo>[^/\s)\]?#]+)/pending/"
    r"(?P<fname>[^/\s)\]?#]+)")


def rewrite_pending_attachment_urls(body_text: str, owner: str, repo: str,
                                    issue_number, *,
                                    expires: int = _ATTACH_URL_EXPIRES) -> str:
    """把正文中旧 ``pending/`` 附件链接回写为正式归档路径（Issue #5347）。

    覆盖两种历史形态：
    - OBS 签名 URL（``https://…/issue_attachments/{owner}/{repo}/pending/{file}?…``）；
    - 平台静态相对/绝对 URL（``…/static/issue_attachments/{owner}/{repo}/pending/{file}``）。

    目标 URL 一律经 `_attach_url` 生成，与附件列表同源；非目标仓库/已归档链接原样保留。
    """
    if not body_text:
        return body_text or ""

    def _same_repo(m) -> bool:
        return m.group("owner") == owner and m.group("repo") == repo

    def _repl_http(m):
        url = m.group(0)
        try:
            from urllib.parse import urlparse
            path = urlparse(url).path
        except Exception:
            return url
        pm = _ATTACH_PATH_PENDING_RE.search(path)
        if not pm or not _same_repo(pm):
            return url
        return _attach_url(owner, repo, issue_number, pm.group("fname"), expires=expires)

    rewritten = _ATTACH_HTTP_URL_RE.sub(_repl_http, body_text)

    def _repl_rel(m):
        if not _same_repo(m):
            return m.group(0)
        # 与 _repl_http / 附件列表同源：一律经 _attach_url，禁止手拼相对路径
        return _attach_url(owner, repo, issue_number, m.group("fname"),
                           expires=expires)

    return _ATTACH_PATH_REL_PENDING_RE.sub(_repl_rel, rewritten)


_ATTACH_BODY_REPAIR_SEEN: set = set()
_ATTACH_BODY_REPAIR_INFLIGHT: set = set()
_ATTACH_BODY_REPAIR_LOCK = threading.Lock()
# 数值五源（架构闸 §9）：来源=本项目既有基线（同值先例，本人已验证）。base 75088438b4
# issues_center.py:1639 _FAILED_RECONCILE_MAX_SCAN 同为 5000 的「扫描上界」policy bound——
# 单进程全量 issue 量级上界；超出整体 clear 重算，代价可忽略。
_ATTACH_BODY_REPAIR_MAX = 5000


def _attach_repair_reserve(key) -> bool:
    """占用一次回写尝试（seen 中已成功/正在进行 → 不再重复）。"""
    with _ATTACH_BODY_REPAIR_LOCK:
        if key in _ATTACH_BODY_REPAIR_SEEN or key in _ATTACH_BODY_REPAIR_INFLIGHT:
            return False
        if len(_ATTACH_BODY_REPAIR_SEEN) > _ATTACH_BODY_REPAIR_MAX:
            _ATTACH_BODY_REPAIR_SEEN.clear()
        _ATTACH_BODY_REPAIR_INFLIGHT.add(key)
        return True


def _attach_repair_finish(key, done: bool) -> None:
    """释放占用；只有「确认无需/回写成功」才记 seen，瞬时失败下次可重试。"""
    with _ATTACH_BODY_REPAIR_LOCK:
        _ATTACH_BODY_REPAIR_INFLIGHT.discard(key)
        if done:
            _ATTACH_BODY_REPAIR_SEEN.add(key)


def repair_issue_pending_attachment_links(repo_key: str, owner: str, repo: str,
                                          issue_number, provider: str = "",
                                          token: str = "") -> bool:
    """历史 Issue 正文 ``pending/`` 链接一次性回写（Issue #5347 兼容兜底）。

    每个 ``(repo_key, issue)`` 仅在「确认无需/回写成功」后进程内短路；无凭据、
    读失败、写失败属瞬时/外部条件缺失，不记 seen，下次仍可重试（线程安全）。
    """
    _key = (str(repo_key or ""), str(issue_number or ""))
    if not _key[1] or not _attach_repair_reserve(_key):
        return False
    _done = False
    try:
        _prov = provider
        if not _prov:
            from src.kernel.repo_key import parse_repo_key
            _prov = parse_repo_key(repo_key)[0]
        _token = token
        if not _token:
            from src.domains.mgmt.public import get_repo_token_with_refresh
            _token = get_repo_token_with_refresh(repo_key) or ""
        if not _token:
            return False
        from src.domains.runtime.vcs.api_client import VcsApiClient, _native_issue_number
        _num = _native_issue_number(issue_number)
        client = VcsApiClient(_prov, _token, owner, repo)
        cur = client.get_issue(_num)
        if not isinstance(cur, dict) or "error" in cur:
            return False
        _body = str(cur.get("body") or cur.get("description") or "")
        if not _body or "pending/" not in _body:
            _done = True
            return False
        _new = rewrite_pending_attachment_urls(
            _body, owner, repo, issue_number, expires=_ATTACH_SYNC_URL_EXPIRES)
        if _new == _body:
            _done = True
            return False
        _resp = client.update_issue_body(_num, _new, title=str(cur.get("title") or ""))
        if isinstance(_resp, dict) and "error" in _resp:
            return False
        _done = True
        log.info(f"attachment body links repaired: {owner}/{repo}/#{issue_number}")
        return True
    except Exception as e:
        log.warning(f"attachment body link repair failed {owner}/{repo}/#{issue_number}: {e}")
        return False
    finally:
        _attach_repair_finish(_key, _done)


_PENDING_REDIRECT_CACHE: dict = {}
_PENDING_REDIRECT_LOCK = threading.Lock()
# 数值五源（架构闸 §9）：MISS=30s 来源=既有基线（本人已验证，base 75088438b4
# issues_center.py:4097 DEDUP_RECHECK_DELAY_SEC 缺省 30s 同值）；HIT=3600s 来源=
# 本项目实测（evidence-v2/numeric_measurements.md 实验 4）。实测：命中缓存
# 0.001ms vs 冷路径全量重扫 0.553ms（本地 50 归档目录，n=100/200，约 500 倍）；
# 命中说明重定向目标已稳定，3600s 避免同一旧链接每次正文渲染全量重算——实测
# 方向性支持（OBS 枚举模式成本更高，本地数字为收益下界，OBS 未测）。
_PENDING_REDIRECT_TTL_HIT = 3600.0
_PENDING_REDIRECT_TTL_MISS = 30.0


def _pending_redirect_cache_get(key):
    _now = time.time()
    with _PENDING_REDIRECT_LOCK:
        _hit = _PENDING_REDIRECT_CACHE.get(key)
        if _hit and (_now - _hit[0]) < _hit[2]:
            return True, _hit[1]
        if _hit:
            _PENDING_REDIRECT_CACHE.pop(key, None)
    return False, None


# 重定向解析缓存条目上限。该值 UNDECIDED（登记见 docs/issue-5347/
# pending-values.md「待决策数值」节）：需要单进程待解析 pending/ 链接
# 并发量与每条内存占用的实测（当前每条 (key, (ts, url, ttl)) 量级 <256B，
# 1024 条 ≈ 256KB 封顶，超出按插入序淘汰最旧一半）后定案；
# 当前 1024 为临时工作值（2^10 常规档位，非 measured 值）。env 不可配：
# 该缓存仅 302 兜底路径使用，非关键业务链。
_PENDING_REDIRECT_CACHE_MAX = 1024


def _pending_redirect_cache_put(key, target) -> None:
    _ttl = _PENDING_REDIRECT_TTL_HIT if target else _PENDING_REDIRECT_TTL_MISS
    with _PENDING_REDIRECT_LOCK:
        _PENDING_REDIRECT_CACHE[key] = (time.time(), target, _ttl)
        if len(_PENDING_REDIRECT_CACHE) > _PENDING_REDIRECT_CACHE_MAX:
            # 按插入序淘汰最旧一半（OrderedDict 语义），与注释声明一致。
            for _k in list(_PENDING_REDIRECT_CACHE)[:len(_PENDING_REDIRECT_CACHE) // 2]:
                _PENDING_REDIRECT_CACHE.pop(_k, None)


def resolve_pending_attachment_redirect(owner: str, repo: str, filename: str):
    """解析旧 ``pending/{filename}`` 链接对应的正式归档 URL（历史链接 302 兜底）。

    文件名是 UUID，跨归档目录唯一；按 repo 级前缀枚举（OBS）或扫描本地
    ``owner/repo/<issue_number>/`` 目录定位，命中返回正式 URL，否则 None。
    结果按 ``(owner, repo, filename)`` 做有界 TTL 缓存（命中 1h / 未命中 30s），
    避免每次旧链接请求都全量枚举 OBS 前缀。找不到返回 None，调用方回落静态 404。
    """
    _fname = str(filename or "").strip()
    if not _fname or "/" in _fname or _fname in (".", ".."):
        return None
    _ck = (owner, repo, _fname)
    _cached, _target = _pending_redirect_cache_get(_ck)
    if _cached:
        return _target
    _target = None
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage:
            prefix_key = _attach_obs_key(owner, repo, "", "").rstrip("/") + "/"
            for key in storage.list_keys(prefix_key):
                if not key.endswith("/" + _fname):
                    continue
                _dir = key.rsplit("/", 2)[-2]
                if _dir == "pending":
                    continue
                _target = _attach_url(owner, repo, _dir, _fname, storage=storage)
                break
        else:
            base_dir = _attach_base_dir(owner, repo, "")
            if os.path.isdir(base_dir):
                for _dir in sorted(os.listdir(base_dir)):
                    if _dir == "pending":
                        continue
                    if os.path.isfile(os.path.join(base_dir, _dir, _fname)):
                        _target = _attach_url(owner, repo, _dir, _fname, storage=None)
                        break
    except Exception as e:
        log.warning(f"resolve pending attachment redirect failed {owner}/{repo}/{_fname}: {e}")
        return None
    _pending_redirect_cache_put(_ck, _target)
    return _target


def _attachments_markdown_block(attachments) -> str:
    """Issue #648：把附件清单拼为「## 附件」markdown 链接清单（GitCode 同步过渡方案）。

    图片用 ![]()（可直接预览），其余用 []()（下载链接）；
    空清单/无效条目返回空串（调用方按需追加）。
    """
    lines = []
    for _att in attachments or []:
        if not isinstance(_att, dict):
            continue
        _fname = str(_att.get("filename") or "").strip()
        _url = str(_att.get("url") or "").strip()
        if not _fname or not _url:
            continue
        if _att.get("is_image"):
            lines.append(f"![{_fname}]({_url})")
        else:
            lines.append(f"[{_fname}]({_url})")
    if not lines:
        return ""
    return "\n\n## 附件\n" + "\n".join(lines)

def sync_issue_attachment_comment(repo_key: str, issue_number, attachment: dict) -> bool:
    """Issue #648 过渡方案：附件上传后向 VCS issue 同步「## 附件」链接清单评论。

    best-effort：token 获取 / VCS 调用失败仅记日志并返回 False，不影响上传主流程。
    仅支持 gitcode（GitHub 附件同步不在本次范围）。
    """
    try:
        from src.kernel.repo_key import parse_repo_key
        _prov, owner, rname = parse_repo_key(repo_key)
        # S74/D49：附件同步评论卡化——原 `if _prov != "gitcode": return
        # False` 把 gitee 等平台整族静默跳过；token 走 provider 感知策略链
        # （get_repo_token_with_refresh：devops_agent_session/仓库 bot/全局
        # bot/用户 token 四级），客户端按 provider 构造。
        _att = dict(attachment) if isinstance(attachment, dict) else {}
        _url = str(_att.get("url") or "")
        # Issue #648：传入 url 是 OBS 7 天签名 URL，GitCode 评论永久存在会到期失效；
        # OBS 后端启用时按对象键重新签发长效链接（本地降级路径 URL 本身永久，无需处理）
        if _url:
            try:
                from src.domains.runtime.storage import get_storage
                _storage = get_storage()
                if _storage:
                    # 文件名只能从 URL 的 **path** 里取：OBS 签名串（Signature=…）
                    # 本身可能含 "/"，按整串 rsplit 会把签名碎片当文件名，
                    # 重新签发出来的对象键不存在 → 评论链接 404（2026-11-06 实障）。
                    from urllib.parse import urlparse
                    _safe_name = urlparse(_url).path.rsplit("/", 1)[-1]
                    if _safe_name:
                        _att["url"] = _attach_url(
                            owner, rname, issue_number, _safe_name,
                            expires=_ATTACH_SYNC_URL_EXPIRES, storage=_storage)
            except Exception as e:
                log.warning(f"attachment sync comment long-url resign failed "
                            f"repo={repo_key} #{issue_number}: {e}")
        _md = _attachments_markdown_block([_att])
        if not _md:
            return False
        from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
        token = get_repo_token_with_refresh(repo_key) or ""
        if not token:
            log.warning(f"attachment sync comment skipped: no repo token repo={repo_key}")
            return False
        from src.domains.runtime.vcs.api_client import VcsApiClient
        client = VcsApiClient(_prov, token, owner, rname)
        client.post_issue_comment(_native_issue_number(issue_number), _md.strip())
        log.info(f"attachment sync comment posted: repo={repo_key} issue=#{issue_number}"
                 f" file={(attachment or {}).get('filename')}")
        return True
    except Exception as e:
        log.warning(f"attachment sync comment failed repo={repo_key} #{issue_number}: {e}")
        return False

def _attach_cleanup_dir(owner: str, repo: str, issue_number):
    """删除整个 issue 的附件目录。任务完成/取消时调用。"""
    from src.domains.runtime.storage import get_storage
    storage = get_storage()
    if storage:
        prefix_key = _attach_obs_key(owner, repo, issue_number, "")
        count = storage.delete_prefix(prefix_key)
        if count > 0:
            log.info(f"Attachment cleanup: deleted {count} OBS objects for {owner}/{repo}/{issue_number}")
        return
    import shutil
    _attach_dir = _attach_base_dir(owner, repo, issue_number)
    if os.path.isdir(_attach_dir):
        shutil.rmtree(_attach_dir, ignore_errors=True)
        log.info(f"Attachment cleanup: removed {_attach_dir}")

def _user_image_ext(url: str, content_type: str = "") -> str:
    """从 URL 末段/Content-Type 推断图片扩展名（默认 .png）。"""
    last = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    ext = os.path.splitext(last)[1].lower()
    if ext in _ATTACH_IMAGE_EXTS:
        return ext
    ct_map = {"image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
              "image/svg+xml": ".svg", "image/bmp": ".bmp"}
    return ct_map.get(content_type, ".png")

def _collect_issue_user_images(owner: str, repo: str, issue_number, texts, repo_key: str = "") -> dict:
    """提取 Issue 正文/评论中 raw.gitcode.com/user-images 图片链接并鉴权下载转存为平台附件。

    复用 _attach_save 存储语义（OBS 签名 URL 或 /static/issue_attachments/）。
    返回值 {"ok": [{"filename", "url", "size"}], "failed": [{"url", "reason"}]}，
    顶层异常不外抛（返回带 error 字段的降级结果）。
    """
    from src.domains.runtime.vcs.api_client import (extract_gitcode_user_image_urls, USER_IMAGE_MAX_COUNT)

    def _classify(u: str, content_type: str):
        return (None, _user_image_ext(u, content_type))

    return _collect_authed_attachments(
        owner, repo, issue_number, texts, repo_key,
        extract_urls=extract_gitcode_user_image_urls,
        download_method="download_user_image", max_count=USER_IMAGE_MAX_COUNT,
        classify=_classify, filename_prefix="user-image")


def _get_task_issue_info(task_id: int) -> tuple[str, int, str] | None:
    """从 tasks 表取 repo_key + issue_number + conversation_id（关联 agent_tasks 的键）。"""
    with db_lock:
        c = _rt_db.cursor()
        row = _issue_repo.select_task_issue_info(c, task_id)
    if not row:
        return None
    return row[0], row[1], row[2] or ""

def _find_agent_task_ids(repo_key: str, issue_number) -> list[str]:
    """按 repo_key + issue_id 关联 agent_tasks（agent 执行产生的 task_messages 以此为外键）。

    issue_number 兼容 int / str：
    - int 56 或 '56' → 规范化为 '#56'（agent_tasks.issue_id 统一带 # 前缀存储）
    - '#56' → 原样使用
    """
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key)
    iid = str(issue_number).strip()
    if not iid.startswith("#"):
        iid = "#" + iid
    with db_lock:
        c = _rt_db.cursor()
        return _issue_repo.select_agent_task_ids(c, rk, iid)

def _build_assignee_filter(assignees: str, clauses: list, params: list):
    """将逗号分隔的 assignees 转成 SQL 过滤（单值 =? / 多值 IN），就地追加到 clauses/params。"""
    _list = [a.strip() for a in (assignees or "").split(",") if a.strip()]
    if len(_list) == 1:
        clauses.append("assignee=?")
        params.append(_list[0])
    elif len(_list) > 1:
        clauses.append(f"assignee IN ({','.join('?' * len(_list))})")
        params.extend(_list)

def _build_creator_filter(creators: str, clauses: list, params: list):
    """Issue #805：将逗号分隔的 creators 转成 created_by SQL 过滤（单值 =? / 多值 IN）。

    与 _build_assignee_filter 并列：assignees 仍按责任人过滤（向后兼容），
    creators 按创建人过滤（与 GitCode issue 作者口径一致）。
    """
    _list = [a.strip() for a in (creators or "").split(",") if a.strip()]
    if len(_list) == 1:
        clauses.append("created_by=?")
        params.append(_list[0])
    elif len(_list) > 1:
        clauses.append(f"created_by IN ({','.join('?' * len(_list))})")
        params.extend(_list)

# ===================== Issue #2082（#2082 移植）：issues 组公共分页语义 =====================

# 分页上限：per_page 超上限夹取到 100（不 400，防 Agent 流水线因参数被拒中断，
# 与 milestones #900 / git-repo 组口径一致）
ISSUES_PER_PAGE_MAX = 100


def issues_default_per_page() -> int:
    """issues 组默认每页条数（灰度开关 ISSUES_DEFAULT_PER_PAGE，Issue #2082）。

    - 未设置 / 非法值 → 默认 20（终结默认全量倾泻）
    - 置 0 → 回退 legacy 语义（per_page 缺省 = 不分页，全量+终态截断）
    - 每次调用即时读 env：灰度切换无需重启，值域夹取 [0, ISSUES_PER_PAGE_MAX]
    """
    raw = (os.environ.get("ISSUES_DEFAULT_PER_PAGE") or "").strip()
    if not raw:
        return 20
    try:
        val = int(raw)
    except ValueError:
        return 20
    return max(0, min(ISSUES_PER_PAGE_MAX, val))


def resolve_issues_page_params(page, per_page) -> tuple[int, int]:
    """issues 组公共分页解析（list / mine 共用，Issue #2082 分页语义统一）。

    - page：1-based，缺省/非法 → 1
    - per_page：缺省 → 灰度默认（20，开关置 0 → legacy 全量）；
      0 = 显式全量（逃生口）；> ISSUES_PER_PAGE_MAX 夹取 100
    """
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = max(1, page)
    if per_page is None:
        per_page = issues_default_per_page()
    else:
        try:
            per_page = int(per_page)
        except (TypeError, ValueError):
            per_page = issues_default_per_page()
    per_page = max(0, min(int(per_page), ISSUES_PER_PAGE_MAX))
    return page, per_page


def _batch_fetch_pr_issue_keys(keys: list) -> set:
    """批量查 events 表，返回 issue 本身是 PR 的 (repo_key, issue_id) 集合。

    跨仓库 A2A 场景中，agent 在目标仓库创建 PR（而非 Issue），
    issue 表存的 issue_number 实际是 PR 编号，前端链接应用 /pull/ 而非 /issues/。

    判定收紧（需求详情页标签误判修复）：PR 类事件挂 #N 有两种含义——
    ① 跨仓 A2A 建的"PR 形态需求"（issue_number 即 PR 号，无 issue 生命周期事件）；
    ② 普通真实 Issue 的交付关联（PR resolved/Closes #N，PR 事件只是来交付这个 issue 的，
    issue 侧同时存在 issue_opened 等生命周期事件）。
    ② 不算 PR——否则需求流转到待审核/已完成时详情页 Issue 行错标成 PR。
    只有"存在 PR 事件且从无 issue 生命周期事件"的编号才判为 ①。
    """
    from src.domains.runtime.vcs.event_types import ALL_PR_EVENTS, ALL_ISSUE_EVENTS
    _pr_types = tuple(ALL_PR_EVENTS)
    _issue_types = tuple(ALL_ISSUE_EVENTS)
    out: set = set()
    if not keys:
        return out
    for i in range(0, len(keys), 200):
        _chunk = keys[i:i + 200]
        _ors = " OR ".join(["(repo_key=? AND issue_id=?)"] * len(_chunk))
        _flat = [v for k in _chunk for v in k]
        try:
            with runtime_read(_rt_db) as c:
                _ph = ",".join("?" * len(_pr_types))
                c.execute(
                    f"SELECT DISTINCT repo_key, issue_id FROM events "
                    f"WHERE ({_ors}) AND event_type IN ({_ph})",
                    _flat + list(_pr_types))
                _pr_hits = {(row[0], row[1]) for row in c.fetchall()}
                if not _pr_hits:
                    continue
                # 排除②：同编号存在 issue 生命周期事件 → 真实 Issue，PR 只是交付关联
                _ph2 = ",".join("?" * len(_issue_types))
                _ors2 = " OR ".join(["(repo_key=? AND issue_id=?)"] * len(_chunk))
                c.execute(
                    f"SELECT DISTINCT repo_key, issue_id FROM events "
                    f"WHERE ({_ors2}) AND event_type IN ({_ph2})",
                    _flat + list(_issue_types))
                _issue_hits = {(row[0], row[1]) for row in c.fetchall()}
                out |= (_pr_hits - _issue_hits)
        except Exception as e:
            log.warning(f"batch pr_issue_keys fetch failed: {e}")
    return out

def _batch_fetch_issue_state(keys: list) -> dict:
    """批量查 issue 单表的 stage/scene_id，返回 {(repo_key, issue_id): {"stage":..,"scene_id":..}}（防 N+1）。

    Phase C3：读 issue 卡片行（keys 中 issue_id 为 '#N'，转 issue_number）。
    """
    out: dict = {}
    if not keys:
        return out
    for i in range(0, len(keys), 200):
        _chunk = keys[i:i + 200]
        _ors = " OR ".join(["(repo_key=? AND issue_number=?)"] * len(_chunk))
        _flat = []
        for _k in _chunk:
            _n = str(_k[1]).lstrip("#")
            _flat.extend([_k[0], _native_issue_number(_n) if str(_n or "").strip() else -1])
        try:
            with runtime_read(_rt_db) as c:
                c.execute("SELECT repo_key, issue_number, stage, scene_id FROM issue WHERE " + _ors, _flat)
                for row in c.fetchall():
                    out[(row[0], f"#{row[1]}")] = {"stage": row[2] or "", "scene_id": row[3] or ""}
        except Exception as e:
            log.warning(f"batch issue fetch failed: {e}")
    return out

def _batch_running_agent_tasks(keys: list) -> set:
    """批量查"正在运行"的 agent_tasks，返回 {(repo_key, issue_id)}（防 N+1，Issue #85 雷达动画依据）。

    口径（local-engine-busy-slots-zombie-fix-design.md §8）：与流水线点亮一致。
    认 `running` 与 `pending_self_report` 两种：
    - `running`：任务真正被认领执行；
    - `pending_self_report`：Issue #537 的主控停机中间态，scheduler 明确「视同 running」等待
      worker 自报（见 scheduler.py 的 poll 分支），此时事件仍是 running、流水线仍点亮。
      此前只认 running，导致这类需求卡片**流水线亮着但需求中心没有雷达**（用户侧表现为
      「执行中的卡片没有扫描效果」）。
    `queued`（排队未认领/事件 pending）与 `dispatched`（历史 pull 语义、事件未同步 running）
    仍不算，避免「任务仅排队但雷达已在扫描」的反向不一致。
    """
    out: set = set()
    if not keys:
        return out
    for i in range(0, len(keys), 200):
        _chunk = keys[i:i + 200]
        _ors = " OR ".join(["(repo_key=? AND issue_id=?)"] * len(_chunk))
        _flat = [v for k in _chunk for v in k]
        try:
            with runtime_read(_rt_db) as c:
                c.execute(
                    "SELECT repo_key, issue_id FROM agent_tasks "
                    "WHERE status IN ('running','pending_self_report') AND (" + _ors + ")", _flat)
                out.update((row[0], row[1]) for row in c.fetchall())
        except Exception as e:
            log.warning(f"batch agent_tasks fetch failed: {e}")
    return out

# P1-8：事件状态展示别名 —— events.status='takeover'（本地接手）在 agent_statuses 里
# 归一成 'running'，与流水线卡片（compute_node_statuses / EVENT_STATUS_MAP 的
# takeover→STATUS_RUNNING）同口径；原始值仍以 raw_status 透出。
_EVENT_STATUS_ALIASES = {"takeover": "running"}


def _scene_nodes_for(repo_key: str, scene_id: str) -> list:
    """取场景配置的 nodes（Issue #4707：agent_statuses 按本 Issue 场景节点派生）。

    复用 `get_pipeline_config` 的进程内 60s 缓存（key=(scene_id, repo_key)），批量路径
    不会逐 Issue 重新解析。场景未配置 / 解析异常 → 空表，由调用方回退 `AGENT_ORDER`
    （与 `routes/pipeline.py` 的 `_scene_nodes = ... or AGENT_ORDER` 同款兜底）。
    """
    if not scene_id:
        return []
    try:
        from src.domains.mgmt.public import get_pipeline_config  # 跨域走 owner public
        _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        return [n for n in ((_cfg or {}).get("nodes") or []) if isinstance(n, dict)]
    except Exception as e:
        log.warning(
            f"agent_statuses scene nodes resolve failed (repo={repo_key}, scene={scene_id}): {e}")
        return []


def _agent_status_candidates(issue_events: list, agent_type: str) -> list:
    """某 agent_type 的可参与聚合事件（按 seq 升序）。

    排除两类「不代表节点执行进度」的留痕：
    - Issue #3444：status='skipped'/'deduped' 评论去重留痕（真实 agent_type 仅供审计）；
    - Issue #3201：status='skipped_takeover' 被守门忽略的事件。
    """
    if not agent_type:
        return []
    from src.domains.runtime.pipeline_status import DEDUP_LEFTOVER_STATUSES
    _skip = set(DEDUP_LEFTOVER_STATUSES) | {"skipped_takeover"}
    return [e for e in issue_events if e[2] == agent_type and str(e[3] or "") not in _skip]


def _batch_fetch_agent_statuses(keys: list, scene_ids: dict | None = None,
                                stages: dict | None = None) -> dict:
    """批量查各节点最新事件状态（Issue #126 建卡，Issue #4707 按场景节点派生）。

    从 events 表查每个 (repo_key, issue_id) 下各节点最新事件 status。节点集合优先取
    「本 Issue 实际场景配置的 nodes」（与流水线卡 `_get_issue_pipeline` 同源），空/异常才
    回退经典 `AGENT_ORDER`——固定 5 节点会让 4 节点场景多画 SRE、2 节点场景多画 Coding/QA。

    Args:
        keys: [(repo_key, "#issue_id"), ...]
        scene_ids: {(repo_key, "#issue_id"): scene_id}（Issue 级场景；无值时调用方已回填仓库默认场景）
        stages: {(repo_key, "#issue_id"): issue_state.stage}（done 阶段未执行节点给 skipped，
                与 `compute_node_statuses` 对齐）

    Returns:
        {(repo_key, issue_id): [{agent, label, status, status_num, latest_seq, latest_title}, ...]}
    """
    from src.domains.runtime.routes.pipeline import AGENT_ORDER, AGENT_LABELS, STAGE_STATUS_MAP
    from src.domains.runtime.pipeline_status import (
        DONE_STAGES, STATUS_CANCELLED, STATUS_COMPLETED, STATUS_SKIPPED)

    out: dict = {}
    if not keys:
        return out

    _scene_ids = scene_ids or {}
    _stages = stages or {}

    # 批量查询 events（分 chunk 防 SQL 过长）
    _all_rows = []
    for i in range(0, len(keys), 200):
        _chunk = keys[i:i + 200]
        _ors = " OR ".join(["(repo_key=? AND issue_id=?)"] * len(_chunk))
        _flat = [v for k in _chunk for v in k]
        try:
            with runtime_read(_rt_db) as c:
                c.execute(
                    "SELECT repo_key, issue_id, agent_type, status, seq, title "
                    "FROM events WHERE " + _ors + " ORDER BY seq ASC",
                    _flat
                )
                _all_rows.extend(c.fetchall())
        except Exception as e:
            log.warning(f"batch agent_statuses fetch failed: {e}")

    # 按 (repo_key, issue_id) 分组
    _events_by_key: dict = {}
    for row in _all_rows:
        _key = (row[0], row[1])
        _events_by_key.setdefault(_key, []).append(row)

    # Issue #4707：同批按 (scene_id, repo_key) 只解析一次（进程级 60s 缓存之外再收一层，
    # 避免同场景 N 次调用/日志；也保证同一张表内节点顺序稳定）。
    _nodes_cache: dict = {}
    # 为每个 key 构建 per-node 状态列表
    for key in keys:
        _issue_events = _events_by_key.get(key, [])
        _rk = key[0]
        _scene_id = str(_scene_ids.get(key) or "").strip()
        _scene_key = (_scene_id, _rk)
        if _scene_key not in _nodes_cache:
            _nodes_cache[_scene_key] = _scene_nodes_for(_rk, _scene_id)
        _nodes = _nodes_cache[_scene_key]
        if not _nodes:
            # 空/异常回退：经典 5 节点（顺序与 label 与旧口径逐字相同）
            _nodes = [{"id": a, "tag": a, "name": AGENT_LABELS[i]}
                      for i, a in enumerate(AGENT_ORDER)]
        # done 阶段：未执行节点 skipped、cancelled 归 completed（与流水线卡逐条对齐）
        _is_done = str(_stages.get(key) or "") in DONE_STAGES
        _statuses = []
        for _node in _nodes:
            _agent = str(_node.get("id") or "").strip() or str(_node.get("tag") or "").strip()
            if not _agent:
                continue
            _tag = str(_node.get("tag") or "").strip()
            _label = str(_node.get("name") or "").strip() or _agent
            # row: (repo_key, issue_id, agent_type, status, seq, title)
            # Issue #2268：组织场景节点 id=org_*、事件 agent_type 记的是 tag → id 优先、tag 兜底。
            _agent_events = _agent_status_candidates(_issue_events, _agent)
            if not _agent_events and _tag and _tag != _agent:
                _agent_events = _agent_status_candidates(_issue_events, _tag)
            if not _agent_events:
                _statuses.append({
                    "agent": _agent,
                    "label": _label,
                    "status": "skipped" if _is_done else "pending",
                    "status_num": STATUS_SKIPPED if _is_done else 0,
                    "latest_seq": None,
                    "latest_title": "",
                })
            else:
                _latest = _agent_events[-1]  # seq ASC → 最后一条即最新
                _raw_status = _latest[3] or "pending"
                # P1-8：events.status='takeover'（有人本地接手）在展示口径上等同 running。
                # 流水线卡片侧（compute_node_statuses / EVENT_STATUS_MAP）早已映射成运行中，
                # 这里若原样透传，同一节点会在同页出现「执行中」与「待执行」两种结论。
                _status = _EVENT_STATUS_ALIASES.get(_raw_status, _raw_status)
                _status_num = STAGE_STATUS_MAP.get(_status, 0)
                if _is_done and _status_num == STATUS_CANCELLED:
                    # done 阶段 cancelled 视为 completed（compute_node_statuses 同款）
                    _status, _status_num = "completed", STATUS_COMPLETED
                _row = {
                    "agent": _agent,
                    "label": _label,
                    "status": _status,
                    "status_num": _status_num,
                    "latest_seq": _latest[4],
                    "latest_title": _latest[5] or "",
                }
                if _EVENT_STATUS_ALIASES.get(_raw_status) == _status:
                    # 保留原始口径，供需要区分「本地接手」与「worker 在跑」的调用方使用
                    _row["raw_status"] = _raw_status
                    _row["takeover"] = True
                _statuses.append(_row)
        out[key] = _statuses

    return out

def get_handoff_targets(repo_key: str, issue_number: int, current_scene_id: str = "") -> dict:
    """Issue #337: 计算某需求「可移交目标流水线」列表（列表模式详情移交入口数据源）。

    - 数据源：`get_scenes(repo_key)`（与 /scenes/with-pipeline 同源；仓库作用域即权限过滤，
      调用方仍需先 `check_repo_access`）。
    - 过滤：仅保留含 vod 节点的场景（与 _cross_pipeline_handoff 目标节点约定一致）。
      Issue #450：不再排除当前流水线，目标列表包含当前场景自身（支持同流水线内移交接续）。
    - 返回 {targets: [{id, name, display_name, description, work_branch, scene_type}],
            current_scene_id}。空列表照常返回（前端展示「无可用目标」，非静默失败）。
    """
    from src.domains.mgmt.public import get_scenes  # 跨域走 owner public
    _cur = (current_scene_id or "").strip() or "default"
    targets = []
    try:
        for s in get_scenes(repo_key=repo_key):
            _sid = s.get("id") or ""
            if not _sid:
                continue
            _nodes = s.get("nodes") or []
            _has_vod = any((n.get("id") or n.get("tag")) == "vod" for n in _nodes)
            if not _has_vod:
                continue
            targets.append({
                "id": _sid,
                "name": s.get("name") or _sid,
                "display_name": s.get("display_name") or s.get("name") or _sid,
                "description": s.get("description") or "",
                "work_branch": s.get("work_branch") or "main",
                "scene_type": s.get("scene_type") or "standard",
            })
    except Exception as _e:
        log.warning(f"get_handoff_targets failed repo={repo_key} issue=#{issue_number}: {_e}")
        targets = []
    return {"targets": targets, "current_scene_id": _cur}

# Issue #4356 / #4354：出口空 stage 归一告警去重（进程内，按 (repo_key, issue_number)）。
# 15 行存量脏行 × 每小时列表请求数 = 174~244 条/小时同文案 WARN（4 台主控合计），
# 把真实告警淹没。首见保留一条 WARN（可观测性不丢），同 key 复现降 debug。
# 脏行由 backfill 迁移 202611250010 收敛后，本集合自然不再增长。
_STAGE_EMPTY_WARNED_MAX = 2048
_stage_empty_warned: set = set()


def _warn_stage_empty_once(repo_key: str, issue_number, exit_name: str = "mine/query_tasks") -> None:
    """空 stage 归一告警去重：同一 ``(repo_key, issue_number)`` 进程内只 WARN 一次。

    容量上限 2048，超限整体清空（脏行修完后不残留无界集合；清空后最多再刷一轮 WARN，
    不会放大到「每请求一条」）。归一逻辑本身不变，仅降噪。
    """
    _key = (str(repo_key or ""), str(issue_number))
    _msg = (f"issues: issue #{issue_number} stage empty from issue table "
            f"({exit_name} exit), normalized to 'vod'")
    if _key in _stage_empty_warned:
        log.debug(f"{_msg} (repeat, warn suppressed)")
        return
    if len(_stage_empty_warned) >= _STAGE_EMPTY_WARNED_MAX:
        _stage_empty_warned.clear()
    _stage_empty_warned.add(_key)
    log.warning(_msg)


def _operator_scene_name(raw_carried) -> str:
    """Extract the opener-supplied scene name from issue.carried_context (Issue #5455).

    Stored under ``operator_scene_name`` by create_task_via_issue when the create
    body carries ``scene_name``. Invalid/legacy JSON degrades to "" (registry path).
    """
    if not raw_carried:
        return ""
    try:
        import json as _json
        _cc = _json.loads(raw_carried) if isinstance(raw_carried, str) else raw_carried
        if isinstance(_cc, dict):
            return str(_cc.get("operator_scene_name") or "").strip()
    except Exception as _e:  # noqa: BLE001 - malformed legacy context must not break cards
        log.debug(f"operator_scene_name parse failed: {_e}")
    return ""


def _nicknames_by_usernames(usernames) -> dict:
    """{username_lower: nickname}；账号表读取失败返回 {} 并告警。

    昵称是展示增强，读不到时由展示层回退账号名，不阻断列表/详情。
    """
    try:
        from src.domains.mgmt.public import nicknames_by_usernames
        return nicknames_by_usernames(usernames)
    except Exception as e:
        log.warning(f"_nicknames_by_usernames failed: {e}")
        return {}


def _query_tasks(where: str, params: list, order_by: str, include_user_id: bool = False,
                 limit: int = None, offset: int = 0) -> list[dict]:
    """查询 tasks 并富化（scene / stage / is_running / is_pr）为对外 dict（my_tasks / repo_all_tasks 共享）。

    - where / params / order_by 由调用方构造（列与排序方向经白名单，值参数化，防注入）
    - include_user_id: 结果是否包含 user_id（repo_all 需要）
    - limit/offset（Issue #542）：可选真分页（None=不限，返回全部）
    - issue_state / agent_tasks 均批量查询，避免逐任务 N+1
    - is_pr: 批量查 events 表 event_type 判断是否为 PR 事件（跨仓库 A2A 场景 issue_number 实际是 PR 编号）
    """
    _select = (
        "SELECT id, assignee, repo_key, issue_number, title, task_description, conversation_id, "
        "status, completed_reason, created_at, completed_at, is_subtask_mode, parent_issue_number, parent_issue_id, created_by, org_id"
        + (", user_id" if include_user_id else "")
        + ", vcs_exists, vcs_checked_at, carried_context, stage, scene_id"
    )
    _vcs_idx = 16 + (1 if include_user_id else 0)
    _carried_idx = _vcs_idx + 2
    _stage_idx = None
    _scene_idx = None
    _limit_sql = ""
    if limit is not None and int(limit) > 0:
        _limit_sql = f" LIMIT {int(limit)} OFFSET {int(offset)}"
    with runtime_read(_rt_db) as c:
        try:
            c.execute(f"{_select} FROM issue WHERE {where} ORDER BY {order_by}{_limit_sql}", params)
            rows = c.fetchall()
            _col_idx = {d[0]: i for i, d in enumerate(c.description or [])}
            _stage_idx = _col_idx.get("stage")
            _scene_idx = _col_idx.get("scene_id")
        except Exception as e:
            log.warning(f"Task query failed: {e}")
            rows = []
    if not rows:
        return []

    _keys = [(r[2] or "", f"#{r[3]}") for r in rows]
    if _stage_idx is not None and _scene_idx is not None:
        _stage_map = {}
        for r in rows:
            _stage_map[(r[2] or "", f"#{r[3]}")] = {
                "stage": r[_stage_idx] or "",
                "scene_id": r[_scene_idx] or "",
            }
    else:
        _stage_map = _batch_fetch_issue_state(_keys)
    _running = _batch_running_agent_tasks(_keys)
    # 创建人/负责人昵称一次批量查（按账号集合），列表/我的需求共用，杜绝逐行 N+1。
    _nick_map = _nicknames_by_usernames(
        [name for r in rows for name in (r[1], r[14])])

    # Issue #415: 仓库默认场景缓存（无 Issue 级场景时展示回退用，managed_repos.dev_scene）
    _repo_default_scene: dict[str, str] = {}
    for idx, r in enumerate(rows):
        _rk = _keys[idx][0]
        if _rk in _repo_default_scene:
            continue
        try:
            from src.domains.mgmt.public import get_repo_scene  # 跨域走 owner public
            _repo_default_scene[_rk] = get_repo_scene(_rk) or ""
        except Exception:
            _repo_default_scene[_rk] = ""

    # Issue #4707：agent_statuses 按「本 Issue 实际场景的 nodes」派生——必须先于批量取状态
    # 解析好场景（原实现把这段解析留在调用之后，取状态时拿不到场景，只能退固定 AGENT_ORDER
    # → 4 节点场景多画 SRE）。口径与下方展示列一致：Issue 级 scene_id 优先，回退仓库默认场景。
    _issue_scene_ids: dict[tuple, str] = {}
    _issue_stages: dict[tuple, str] = {}
    for idx, r in enumerate(rows):
        _st = _stage_map.get(_keys[idx])
        _issue_scene_ids[_keys[idx]] = (
            ((_st.get("scene_id") or "") if _st else "")
            or _repo_default_scene.get(_keys[idx][0], ""))
        _issue_stages[_keys[idx]] = (_st.get("stage") or "") if _st else ""

    _agent_status_map = _batch_fetch_agent_statuses(
        _keys, scene_ids=_issue_scene_ids, stages=_issue_stages)
    _pr_issue_keys = _batch_fetch_pr_issue_keys(_keys)

    # Issue #5455: pre-resolve (scene_name, source) in batch via the single-point
    # resolver. Key includes the operator-supplied name (read from
    # issue.carried_context) because it overrides the registry.
    from src.domains.runtime.scene_name_resolve import resolve_scene_name
    _scene_name_cache: dict[tuple, tuple[str, str]] = {}
    for idx, r in enumerate(rows):
        _rk = _keys[idx][0]
        _issue_scene_id = _issue_scene_ids.get(_keys[idx], "")
        _op_name = _operator_scene_name(r[_carried_idx] if len(r) > _carried_idx else "")
        _scene_key = (_issue_scene_id, _rk, _op_name)
        if _scene_key not in _scene_name_cache:
            _scene_name_cache[_scene_key] = resolve_scene_name(
                _issue_scene_id, repo_key=_rk, operator_name=_op_name)

    tasks_out = []
    for idx, r in enumerate(rows):
        _rk, _issue_id = _keys[idx]
        _st = _stage_map.get((_rk, _issue_id))
        _issue_scene_id = (_st.get("scene_id") or "") if _st else ""
        _stage = (_st.get("stage") or "") if _st else ""
        # Issue #4354：合成卡（issue_number=0 / pr_* 伪 id）不是真实需求——固定
        # synthetic/pr 口径且**逐行 WARNING 豁免**（原 3 行 × ~80 请求/小时 ≈ 244 条/h）。
        _is_synthetic = _is_synthetic_ident(r[3])
        if _is_synthetic:
            _stage = _SYNTHETIC_STAGE
        elif not _stage:
            # Issue #2111（#1214/#1999 遗留收敛，#1214 移植）：/mine 出口空值归一——建档/阶段推进
            # 窗口 issue 表该列可为 NULL/空串，原样透传（""）与 detail/list 出口
            # 「恒非空 vod」口径分歧；与 DB 默认值一致归一并打 warning 保留可观测性。
            # Issue #4356：告警按 (repo_key, issue_number) 进程内去重（首见 WARN、复现 debug），
            # 否则同一脏行每次列表请求都刷一条（174+ 条/小时）。归一逻辑本身不变。
            _warn_stage_empty_once(_rk, r[3])
            _stage = "vod"
        if _issue_scene_id:
            _scene_id = _issue_scene_id
            _scene_source = "vod"  # VOD 识别
        else:
            # 无 Issue 级场景 → 仓库默认场景（Issue #415：回退展示，避免详情页显示 --）
            _scene_id = _repo_default_scene.get(_rk, "")
            _scene_source = "repo_default"
        _op_scene_name = _operator_scene_name(r[_carried_idx] if len(r) > _carried_idx else "")
        _scene_name, _scene_name_source = _scene_name_cache.get(
            (_scene_id, _rk, _op_scene_name), ("", "none"))
        _has_running_agent = bool(r[3]) and _stage in ("vod", "issue", "coding", "qa", "sre") and ((_rk, _issue_id) in _running)
        # Issue #2072: 数值形态的字符串编号归一为 int（与 DB 列/Pydantic 模型/其他端点一致）。
        # 但不能无条件 int()——gitee 等平台的 issue_number 是字母 ident（如 IKSQ4O），
        # 强转会抛 ValueError 把整页打成 500。统一走 _native_issue_number：
        # 数字→int，非数字 ident→原样 str（仓库既有一等数据形态，见 db_setup 的
        # 「非数字 ident 按 text 原样存储」与 event_pipeline 的写入口径）。
        _issue_number = _native_issue_number(r[3])
        _status_text = issue_status_text(r[7])
        # Issue #6514：列表/我的需求出口的 number 与 state 恒非 null。
        # 合成卡没有平台编号，以持久化卡片主键派生稳定引用；真实卡用平台原生编号。
        # state 为卡片生命周期态（open/closed），与 provider 原生态 issue_vcs_state 分离。
        if _is_synthetic:
            _card_number = synthetic_card_ref(r[3], r[0])
            _card_state = "synthetic"
        else:
            _card_number = _issue_number
            _card_state = ("closed" if _status_text in _ISSUE_TERMINAL_STATUSES
                           else "open")
        # incomplete：编号不可用于真实的查重/关联（合成卡、非原生 ident）时显式标注，
        # 供 CLI 输出告警而非静默误用。
        _card_incomplete = bool(_is_synthetic) or not is_actionable_issue_number(r[3])
        item = {
            "id": r[0], "assignee": r[1], "repo_key": r[2], "issue_number": _issue_number,
            "number": _card_number,
            "state": _card_state,
            "incomplete": _card_incomplete,
            "title": r[4] or "", "task_description": r[5] or "",
            "conversation_id": r[6] or "", "status": _status_text,
            "completed_reason": r[8] or "", "created_at": normalize_event_time(r[9]), "completed_at": normalize_event_time(r[10]),
            "is_subtask_mode": r[11] or 0,
            "parent_issue_number": r[12] or 0,
            "parent_issue_id": r[13] or "",
            # Issue #805: 创建人（issue.created_by，建档固化，不随 assignee 流转变化）
            "creator": r[14] or "",
            # Issue #6441：人员昵称（优先展示）；无账号/无昵称为空串，前端回退账号名。
            "creator_nickname": _nick_map.get((r[14] or "").strip().lower(), ""),
            "assignee_nickname": _nick_map.get((r[1] or "").strip().lower(), ""),
            # 组织需求/子单所属组织：需求中心据此加载组织下派详情。
            "org_id": r[15] or "",
            "scene_id": _scene_id,
            "scene_name": _scene_name,
            "scene_name_source": _scene_name_source,
            "scene_source": _scene_source,
            "stage": _stage,
            # Issue #4354：合成卡标识（前端据此隐藏 `#0` 并标注「PR 订阅卡」）。
            "is_synthetic": _is_synthetic,
            "synthetic_kind": _synthetic_kind(r[3]),
            "is_running": _has_running_agent,
            "agent_statuses": _agent_status_map.get((_rk, _issue_id), []),
            "is_pr": (_rk, _issue_id) in _pr_issue_keys,
            # Issue #995：VCS 存在性（默认 1=未知/存在；0=VCS 侧已删除）；未知列值按存在处理。
            "vcs_exists": bool(r[_vcs_idx]) if r[_vcs_idx] is not None else True,
            "vcs_checked_at": r[_vcs_idx + 1] or "",
            # Issue #995 spec 验收面（2026-11-13 补齐）：存在性核验结果语义字段。
            # - vcs_check：ok=已核验存在 / missing=已核验删除（仅审计模式可见）
            #   / unavailable=未核验（索引失败/后台未跑，fail-open 按存在处理）
            # - is_vcs_deleted：vcs_check=missing 的布尔投影（前端过滤/标记）
            "is_vcs_deleted": (r[_vcs_idx] == 0 and bool(r[_vcs_idx + 1])),
            "vcs_check": ("missing" if (r[_vcs_idx] == 0 and r[_vcs_idx + 1])
                          else ("ok" if r[_vcs_idx + 1] else "unavailable")),
        }
        if include_user_id:
            item["user_id"] = r[16] or 0
        tasks_out.append(item)
    return tasks_out

from src.domains.runtime.vcs.api_client import _native_issue_number  # S73：issue ident 平台原生形态

def _mirror_repo_keys(repo_key: str) -> "list[str]":
    """查找同仓多平台镜像 repo_key 全集（S97/D72 仓库能力抽象）。

    managed_repos 表中同一 owner/repo 可能同时存在多平台记录
    （gitcode:/github:/gitee:/gitlab:…），通过 full_name 匹配、平台卡集合
    界定候选前缀。返回除 repo_key 自身外的全部镜像键（顺序稳定）。
    找不到返回空表。
    """
    try:
        from src.kernel.repo_key import split_owner_repo, repo_key_candidates
        from src.domains.mgmt import public as _mgmt_public_mirror
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return []
        full = f"{owner}/{repo}"
        cands = [c for c in repo_key_candidates(full) if c != repo_key]
        if not cands:
            return []
        # managed_repos 归 mgmt：候选键求交集，块内 ORDER BY repo_key 与原语句一致
        return _mgmt_public_mirror.repo_keys_existing_any(cands)
    except Exception as e:
        log.warning(f"find mirrors for {repo_key} failed: {e}")
        return []

def _notify_done(repo_key: str, issue_number: int, text: str) -> None:
    """完成通知（A4）：扇出到该用户全部已连接渠道；异常不影响结单主流程。"""
    try:
        from src.domains.runtime.im.notify import notify_issue_event
        notify_issue_event(repo_key, issue_number or 0, "done", text)
    except Exception as _e:
        log.warning(f"[im-notify] done notify failed {repo_key}#{issue_number}: {_e}")

def _is_auto_transferred_attachment(name: str) -> bool:
    """判断附件名是否由平台自动转存（评论媒体/编辑器图片）而来。"""
    if not name:
        return False
    return name.startswith(_AUTO_TRANSFER_PREFIXES)

def _cleanup_auto_transferred_attachments(repo_key: str, issue_number) -> int:
    """Issue #1748：回收平台自动转存的评论媒体/编辑器图片，保留用户手工附件。

    issue 确认完成/取消时调用。单条评论的自动转存副本对已关闭 issue 无复用价值，
    但用户手工上传的附件（可能是交付依据/证据）不能删，故不做整目录清理。
    异常一律吞掉，清理失败不影响关闭流程；返回删除数量。
    """
    removed = 0
    try:
        from src.kernel.repo_key import split_owner_repo
        _owner, _rname = split_owner_repo(repo_key)
        if not _owner or not _rname:
            return 0
        _num = str(issue_number)
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage:
            # Issue #1748 复审：OBS 模式下 list_keys + 每对象 delete_object 都是网络往返
            # （N 个文件 ≈ N+1 RTT），不能挂在「关闭/取消 issue」的同步链路上 →
            # 丢给后台线程执行，接口立即返回（清理失败只丢日志，不影响业务）。
            def _reap_obs() -> None:
                _n = 0
                try:
                    for _key in storage.list_keys(_attach_obs_key(_owner, _rname, _num, "")):
                        if _is_auto_transferred_attachment(os.path.basename(str(_key))):
                            if storage.delete_object(_key):
                                _n += 1
                except Exception as _e:
                    log.warning(f"Attachment cleanup (obs, async) failed: {_e}")
                if _n:
                    log.info(f"Attachment cleanup (auto-transferred): {_n} object(s) "
                             f"for {_owner}/{_rname}/{_num}")
            import threading
            threading.Thread(target=_reap_obs, name="attach-reap", daemon=True).start()
            return 0
        _dir = _attach_base_dir(_owner, _rname, _num)
        if os.path.isdir(_dir):
            for _name in os.listdir(_dir):
                if not _is_auto_transferred_attachment(_name):
                    continue
                try:
                    os.remove(os.path.join(_dir, _name))
                    removed += 1
                except OSError as _e:
                    log.warning(f"Attachment cleanup: remove {_name} failed: {_e}")
            if removed:
                log.info(f"Attachment cleanup (auto-transferred): {removed} file(s) in {_dir}")
    except Exception as _e:
        log.warning(f"Auto-transferred attachment cleanup failed: {_e}")
    return removed

def cancel_issue_rows(c, repo_key: str, issue_number: int) -> int:
    """Issue #1741：把同一 repo_key+issue_number 的可取消行统一置为终态取消。

    评论取消路径（cancel_issue_task）与 cancel 端点共用，避免跨层重复实现；
    completed/cancelled 行保持终态不变，重复取消不再刷新 completed_at（幂等）。
    """
    _ph = ",".join("?" for _ in _CANCELLABLE_ISSUE_STATUSES)
    c.execute(
        "UPDATE issue SET status='cancelled', completed_reason='user_cancelled', completed_at=datetime('now') "
        "WHERE repo_key=? AND issue_number=? AND status IN (" + _ph + ")",
        (repo_key, issue_number, *_CANCELLABLE_ISSUE_STATUSES))
    return c.rowcount

def _create_issue_unified(api_token: str, provider: str, owner: str, repo: str,
                          title: str, body_text: str = "", assignee: str = "",
                          timeout: int = CREATE_HTTP_TIMEOUT,
                          priority: int | None = None, issue_type: str = "") -> dict:
    """D35/S55：建单统一入口——VcsApiClient.create_issue（卡驱动路径 + 方言
    assignee 语义，gitee 自动正确）；存量平台行为由内置卡对齐（github token 头
    + JSON、gitcode form）。供手工建单链与 onboarding 共用，_post_github_issue /
    _post_gitcode_issue 的分派收敛至此。失败抛 RuntimeError（调用方 403/422
    友好化与 401 刷新重试逻辑语义保持）。

    Issue #3349（架构守护条件 3 整改）：``timeout`` 接线建单 POST 的 socket
    超时（默认 ``CREATE_HTTP_TIMEOUT``，spec §4.2），经 VcsApiClient.create_issue
    透传到统一请求入口——此前该常量仅测试引用，生产路径实际走 urllib 默认 30s，
    与 spec 声明的 15s 不符。
    """
    from src.domains.runtime.vcs.api_client import VcsApiClient
    try:
        resp = VcsApiClient(provider, api_token, owner, repo).create_issue(
            title, body_text, assignee=assignee, timeout=timeout,
            priority=priority, issue_type=issue_type)
    except Exception as e:
        raise RuntimeError(f"create issue failed: {e}")
    if not isinstance(resp, dict) or "error" in resp:
        raise RuntimeError(f"create issue failed: {str(resp)[:300]}")
    return resp

def _collect_authed_attachments(owner: str, repo: str, issue_number, texts, repo_key: str, *,
                                extract_urls, download_method: str, max_count: int,
                                classify, filename_prefix: str, use_uuid: bool = False,
                                prefilter=None, analyzer=None) -> dict:
    """Issue #315/#1748 共用采集编排：提取链接 → 鉴权下载 → 白名单校验 → 转存平台附件。

    参数化差异：链接提取函数、下载方法、类型/扩展名判定、文件名策略、预过滤、分析器。
    token 仅服务端构造请求头使用，不写入日志/注入上下文/返回值。
    顶层异常不外抛（返回带 error 字段的降级结果），绝不阻塞 prompt 组装主流程。
    """
    from src.kernel.repo_key import parse_repo_key as _prk
    _provider = _prk(repo_key or f"gitcode:{owner}/{repo}")[0]
    result: dict = {"ok": [], "failed": []}
    try:
        urls: list[str] = []
        for t in texts or []:
            if not t:
                continue
            for u in extract_urls(str(t)):
                if u not in urls:
                    urls.append(u)
        if not urls:
            return result
        # 数量上限：超出部分降级说明（不静默丢弃）
        for u in urls[max_count:]:
            result["failed"].append({"url": u, "reason": "exceeds count limit"})
        urls = urls[:max_count]

        repo_key = repo_key or f"gitcode:{owner}/{repo}"
        token = ""
        try:
            from src.domains.mgmt.public import get_gitcode_token
            token = get_gitcode_token(repo_key=repo_key) or ""
        except Exception:
            token = ""
        if not token:
            for u in urls:
                result["failed"].append({"url": u, "reason": "no repo token"})
            return result

        import uuid
        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(repo_key, token)
        seq = 0
        for u in urls:
            if prefilter is not None and not prefilter(u):
                log.info(f"{filename_prefix} ignored (non-media): {owner}/{repo}/{issue_number}")
                continue
            dl = getattr(client, download_method)(u)
            if "error" in dl:
                result["failed"].append({"url": u, "reason": str(dl["error"])})
                continue
            content_type = str(dl.get("content_type") or "")
            info = classify(u, content_type)
            if not info:
                log.info(f"{filename_prefix} ignored (unsupported type): "
                         f"{owner}/{repo}/{issue_number} ct={content_type or 'unknown'}")
                continue
            kind, ext = info
            if use_uuid:
                # MR !1145 Informational-2：#1748 也用固定前缀（user-attachment-<uuid>），
                # 让「自动转存」可仅凭前缀判定，避免"32 hex + 媒体扩展名"启发式误删
                # 恰好同形的用户手工附件。
                filename = f"{filename_prefix}-{uuid.uuid4().hex}{ext}"
            else:
                seq += 1
                filename = f"{filename_prefix}-{seq}{ext}"
            try:
                url = _attach_save(owner, repo, issue_number, filename, dl["content"])
                item = {"filename": filename, "url": url,
                        "size": dl.get("size", len(dl["content"]))}
                analysis = ""
                if analyzer is not None and kind in ("image", "video"):
                    analysis = analyzer(kind, dl["content"], ext)
                if kind is not None:
                    item["kind"] = kind
                    item["source_url"] = u
                if analyzer is not None:
                    item["analysis"] = analysis
                result["ok"].append(item)
                log.info(f"{filename_prefix} saved: {owner}/{repo}/{issue_number}/{filename} "
                         f"({dl.get('size', 0)} bytes, kind={kind}, analyzed={bool(analysis)})")
            except Exception as e:
                result["failed"].append({"url": u, "reason": f"save failed: {e}"})
    except Exception as e:
        result["error"] = str(e)
        log.warning(f"_collect_authed_attachments failed: {owner}/{repo}/{issue_number} -> {e}")
    return result

def _analyze_media_attachment(kind: str, content: bytes, ext: str = "") -> str:
    """Issue #1748：复用现有图片/视频理解能力分析已下载的评论媒体附件。

    返回带「## 用户上传的图片/视频分析」标题的注入文本；分析不可用时返回空串。
    分析模块缺失/异常一律降级为空串，由上层注入明确原因，不阻塞主流程。
    """
    try:
        if kind == "image":
            from src.domains.runtime.agents.image_understanding import understand_image_from_bytes
            text = understand_image_from_bytes(content, ext or ".png")
        elif kind == "video":
            from src.domains.runtime.agents.image_understanding import understand_video_from_bytes
            text = understand_video_from_bytes(content, ext or ".mp4")
            if text and "## 用户上传的视频分析" not in text:
                text = f"## 用户上传的视频分析\n{text}\n\n## 请基于以上视频信息回答用户问题"
        else:
            return ""
        from src.kernel.prompt_untrusted import sanitize_untrusted_media_analysis
        return sanitize_untrusted_media_analysis(text or "")
    except Exception as e:
        log.warning(f"_analyze_media_attachment failed ({kind}): {e}")
    return ""

def _collect_issue_media_attachments(owner: str, repo: str, issue_number, texts,
                                     repo_key: str = "", analyze: bool = True) -> dict:
    """Issue #1748：提取评论中的 user-attachments 媒体附件并鉴权下载转存为平台附件。

    评论附件直链需登录态（匿名 401），且事件注入原本不含媒体分析，形成双重断链。
    本函数在事件构建期用服务端凭证下载，经 `_attach_save` 转存为平台附件，
    返回无 401 的读取通道 URL，供上层注入媒体分析段落。

    Spec 限定 media-only：非媒体扩展名预过滤、未知类型下载后按 Content-Type 再判，
    非图片/视频一律不落盘不注入；扩展名仅接受媒体白名单并以 UUID 命名。
    返回值顶层异常不外抛（带 error 字段），绝不阻塞 prompt 组装主流程。
    """
    from src.domains.runtime.vcs.api_client import (
        extract_gitcode_user_attachment_urls, USER_ATTACHMENT_MAX_COUNT,
        attachment_kind, _attachment_ext, is_media_attachment_url,
    )

    def _classify(u: str, content_type: str):
        kind = attachment_kind(u, content_type)
        ext = _attachment_ext(u, content_type, kind)
        if kind not in ("image", "video") or not ext:
            return None
        return (kind, ext)

    return _collect_authed_attachments(
        owner, repo, issue_number, texts, repo_key,
        extract_urls=extract_gitcode_user_attachment_urls,
        download_method="download_user_attachment", max_count=USER_ATTACHMENT_MAX_COUNT,
        classify=_classify, filename_prefix="user-attachment", use_uuid=True,
        prefilter=is_media_attachment_url,
        analyzer=_analyze_media_attachment if analyze else None)


# ===== Issue #5316：评论中的非媒体 user-attachments 附件（.md/.pdf/代码包等）=====
# Issue #1748 只转存评论媒体（图片/视频）；用户常把补丁/文档/压缩包放在评论里，
# 匿名直链 401，任务装配拿不到关键输入。本组函数补齐非媒体附件的解析、转存、
# 幂等（file_key + comment_id 决定文件名）与失败回执。
_COMMENT_ATTACHMENT_FILENAME_PREFIX = "user-comment-attachment-"
# 落盘扩展名白名单沿用上传附件允许集，但排除 .html（评论者可控内容进公开静态目录的 XSS 面）。
_COMMENT_ATTACHMENT_ALLOWED_EXTS = _ATTACH_ALL_EXTS - {".html"}
# 结构化元数据清单（Issue #5316 QA Spec#2）：独立对象键，不混入 issue 附件清单。
_COMMENT_ATTACHMENT_META_OBJECT = "issue_comment_attachment_meta"


def parse_comment_attachment_links(text: "str | None") -> list[dict]:
    """Issue #5316：解析评论正文中的 user-attachments 链接为 file_key + original_name。

    统一复用 api_client 的 URL 提取与解析（单一事实源）；去重键为
    (file_key, original_name)（同一评论重复贴同一链接只保留一条），保序。
    """
    if not text:
        return []
    from src.domains.runtime.vcs.api_client import (
        extract_gitcode_user_attachment_urls, parse_gitcode_user_attachment,
    )
    out: list[dict] = []
    seen: set = set()
    for url in extract_gitcode_user_attachment_urls(str(text)):
        info = parse_gitcode_user_attachment(url)
        if not info:
            continue
        key = (info["file_key"], info["original_name"])
        if key in seen:
            continue
        seen.add(key)
        out.append(info)
    return out


def _comment_attachment_ext(original_name: str, content_type: str = "") -> str:
    """Issue #5316：取评论附件落盘扩展名，仅接受白名单；非法返回空串（拒绝落盘）。"""
    from src.domains.runtime.vcs.api_client import _attachment_ext
    return _attachment_ext(original_name, content_type,
                           allowed_exts=_COMMENT_ATTACHMENT_ALLOWED_EXTS)


def _comment_attachment_filename(comment_id: str, file_key: str, original_name: str,
                                 ext: str) -> str:
    """Issue #5316：确定性文件名——完整幂等键的短哈希防截断碰撞，重复拉取即命中。"""
    import hashlib
    _full = "\x00".join((str(comment_id or ""), str(file_key or ""), str(original_name or "")))
    _digest = hashlib.sha256(_full.encode("utf-8")).hexdigest()[:8]
    cid = re.sub(r"[^A-Za-z0-9_.-]", "_", str(comment_id or "0"))[:48]
    fkey = re.sub(r"[^A-Za-z0-9_.-]", "_", str(file_key or "0"))[:48]
    stem = os.path.splitext(original_name or "")[0]
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", stem)[:60] or "attachment"
    return f"{_COMMENT_ATTACHMENT_FILENAME_PREFIX}{cid}-{fkey}-{stem}-{_digest}{ext}"


def _comment_attachment_proxy_url(owner: str, repo: str, source_url: str) -> str:
    """Issue #5316：转存失败时的平台代理只读临时地址（短 TTL 签名，见 issues 路由）。"""
    from urllib.parse import quote
    from src.domains.runtime.vcs.api_client import sign_comment_attachment_proxy
    try:
        from src.domains.mgmt.public import get_browser_callback_url
        base = (get_browser_callback_url() or "").rstrip("/")
    except Exception:
        base = ""
    try:
        exp, sig = sign_comment_attachment_proxy(owner, repo, source_url or "")
    except Exception as e:
        # 签名失败不产出裸 URL（避免未签名端点被复用），代理地址直接缺席。
        log.warning(f"comment attachment proxy sign failed: {e}")
        return ""
    return (f"{base}/api/issues/{owner}/{repo}/comment-attachments/proxy"
            f"?url={quote(source_url or '', safe='')}&exp={exp}&sig={sig}")


def _comment_attachment_meta_key(owner: str, repo: str, issue_number) -> str:
    """Issue #5316：评论附件结构化元数据的对象键（独立前缀，不混入附件目录）。"""
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    return f"{prefix}/{_COMMENT_ATTACHMENT_META_OBJECT}/{owner}/{repo}/{issue_number}.json"


def _load_comment_attachment_meta(owner: str, repo: str, issue_number) -> dict:
    """Issue #5316：读取评论附件元数据清单；缺失/损坏一律降级为空（不阻塞装配）。"""
    import json as _json
    raw = None
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage:
            raw = storage.read_bytes(_comment_attachment_meta_key(owner, repo, issue_number))
        else:
            path = os.path.join(WORKSPACE_DIR, "..", "data", _COMMENT_ATTACHMENT_META_OBJECT,
                                owner, repo, str(issue_number) + ".json")
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    raw = f.read()
    except Exception as e:
        log.warning(f"comment attachment meta read failed {owner}/{repo}/#{issue_number}: {e}")
        return {}
    if not raw:
        return {}
    try:
        data = _json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    except Exception:
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def _save_comment_attachment_meta(owner: str, repo: str, issue_number, entries: dict) -> None:
    """Issue #5316：写回评论附件元数据清单（best-effort，失败仅告警）。"""
    import json as _json
    try:
        payload = _json.dumps({"entries": entries}, ensure_ascii=False,
                              sort_keys=True).encode("utf-8")
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage:
            storage.save_bytes(_comment_attachment_meta_key(owner, repo, issue_number), payload)
        else:
            path = os.path.join(WORKSPACE_DIR, "..", "data", _COMMENT_ATTACHMENT_META_OBJECT,
                                owner, repo, str(issue_number) + ".json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(payload)
    except Exception as e:
        log.warning(f"comment attachment meta write failed {owner}/{repo}/#{issue_number}: {e}")


def _comment_attachment_meta_id(entry: dict) -> tuple:
    """Issue #5316：元数据条目的幂等键（完整 comment_id + file_key + original_name）。"""
    return (str(entry.get("comment_id") or ""), str(entry.get("file_key") or ""),
            str(entry.get("original_name") or ""))


def _comment_id_of(comment) -> str:
    if not isinstance(comment, dict):
        return ""
    for _k in ("id", "comment_id", "note_id"):
        _v = comment.get(_k)
        if _v not in (None, ""):
            return str(_v)
    return ""


def _comment_body_of(comment) -> str:
    if not isinstance(comment, dict):
        return ""
    return str(comment.get("body") or comment.get("note") or comment.get("content") or "")


def _comment_attachment_failed(owner: str, repo: str, item: dict, reason: str) -> dict:
    """Issue #5316：构造统一失败回执项（消除四处重复 failed dict 字面量）。"""
    return {
        "url": item.get("url", ""),
        "comment_id": item.get("comment_id", ""),
        "reason": reason,
        "proxy_url": _comment_attachment_proxy_url(owner, repo, item.get("url", "")),
    }


def _comment_attachment_ok_item(entry: dict, url: str, size, reused: bool = False) -> dict:
    """Issue #5316：构造统一成功项，回传结构化关联元数据（issue/评论/file_key/原名）。"""
    item = {
        "filename": entry.get("filename", ""),
        "url": url,
        "size": size,
        "kind": "file",
        "comment_id": entry.get("comment_id", ""),
        "file_key": entry.get("file_key", ""),
        "original_name": entry.get("original_name", ""),
        "source_url": entry.get("source_url", ""),
    }
    if reused:
        item["reused"] = True
    return item


def _transfer_comment_attachment(client, owner: str, repo: str, issue_number,
                                 p: dict, existing: dict, entry: dict) -> dict:
    """Issue #5316：单个评论附件的下载/保存编排（主函数只负责遍历与汇总）。

    返回 {"skip": True} 表示媒体交由 #1748；{"failed": {...}} 表示显式失败回执；
    {"ok": {...}, "entry": {...}} 表示成功/复用及更新后的结构化元数据条目。
    """
    from src.domains.runtime.vcs.api_client import (
        USER_ATTACHMENT_IMAGE_EXTS, USER_ATTACHMENT_VIDEO_EXTS,
        USER_ATTACHMENT_MAX_SIZE, USER_ATTACHMENT_TIMEOUT,
    )
    _raw_ext = os.path.splitext(p["original_name"] or "")[1].lower()
    if _raw_ext in USER_ATTACHMENT_IMAGE_EXTS or _raw_ext in USER_ATTACHMENT_VIDEO_EXTS:
        # 媒体附件由 Issue #1748 媒体链路转存，避免同源重复落盘。
        return {"skip": True}
    if _raw_ext and _raw_ext not in _COMMENT_ATTACHMENT_ALLOWED_EXTS:
        # 显式非法扩展名（.html/.php/.js 等）直接拒绝，不下发外部内容。
        return {"failed": _comment_attachment_failed(owner, repo, p, "unsupported file type")}

    ext = _comment_attachment_ext(p["original_name"])
    dl = None
    if not ext and not entry.get("filename"):
        # Issue #5316 Spec#3：无扩展名时先下载，按响应 Content-Type 判定合法文档类型。
        dl = client.download_user_attachment_file(
            p["url"], max_size=USER_ATTACHMENT_MAX_SIZE, timeout=USER_ATTACHMENT_TIMEOUT)
        if "error" in (dl or {}):
            return {"failed": _comment_attachment_failed(owner, repo, p, str(dl.get("error")))}
        ext = _comment_attachment_ext(p["original_name"], dl.get("content_type"))
        if not ext:
            return {"failed": _comment_attachment_failed(
                owner, repo, p, "unsupported file type")}

    filename = entry.get("filename") or _comment_attachment_filename(
        p["comment_id"], p["file_key"], p["original_name"], ext)
    _base = {"filename": filename, "comment_id": p["comment_id"],
             "file_key": p["file_key"], "original_name": p["original_name"],
             "issue_number": str(issue_number), "source_url": p["url"]}
    if filename in existing:
        _att = existing[filename]
        entry.update(_base)
        entry["size"] = _att.get("size", 0)
        return {"ok": _comment_attachment_ok_item(
            entry, _att.get("url", ""), _att.get("size", 0), reused=True), "entry": entry}

    if not ext:
        ext = os.path.splitext(filename)[1].lower()
    if dl is None:
        dl = client.download_user_attachment_file(
            p["url"], max_size=USER_ATTACHMENT_MAX_SIZE, timeout=USER_ATTACHMENT_TIMEOUT)
        if "error" in (dl or {}):
            return {"failed": _comment_attachment_failed(owner, repo, p, str(dl.get("error")))}
    try:
        url = _attach_save(owner, repo, issue_number, filename, dl["content"])
    except Exception as e:
        return {"failed": _comment_attachment_failed(owner, repo, p, f"save failed: {e}")}
    entry.update(_base)
    entry["size"] = dl.get("size", len(dl.get("content") or b""))
    entry["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {"ok": _comment_attachment_ok_item(entry, url, entry["size"]), "entry": entry}


def _collect_issue_comment_file_attachments(owner: str, repo: str, issue_number,
                                            comments, repo_key: str = "") -> dict:
    """Issue #5316：评论内非媒体 user-attachments 鉴权下载 + 转存 + issue/comment 关联。

    - 解析/扩展名复用 api_client 单一事实源；无扩展名附件按 Content-Type 判定。
    - 幂等/关联：结构化元数据清单按 (comment_id, file_key, original_name) 关联；
      确定性文件名内嵌完整幂等键的短哈希，避免截断碰撞。
    - 失败：401/410/超时/保存失败均写入 failed（含平台代理只读临时地址），绝不静默。
    - 媒体扩展名交由 Issue #1748 媒体链路处理，本函数跳过，避免重复转存。
    """
    from src.domains.runtime.vcs.api_client import (
        USER_ATTACHMENT_IMAGE_EXTS, USER_ATTACHMENT_VIDEO_EXTS,
        USER_ATTACHMENT_MAX_SIZE, USER_ATTACHMENT_TIMEOUT,
    )
    result: dict = {"ok": [], "failed": []}
    try:
        pairs: list[dict] = []
        seen: set = set()
        for c in comments or []:
            cid = _comment_id_of(c)
            body = _comment_body_of(c)
            if not body:
                continue
            for link in parse_comment_attachment_links(body):
                key = (cid, link["file_key"], link["original_name"])
                if key in seen:
                    continue
                seen.add(key)
                item = dict(link)
                item["comment_id"] = cid
                pairs.append(item)
        if not pairs:
            return result

        repo_key = repo_key or f"gitcode:{owner}/{repo}"
        try:
            existing_list = _attach_list(owner, repo, issue_number) or []
        except Exception:
            existing_list = []
        existing = {a.get("filename"): a for a in existing_list if a.get("filename")}
        entries = _load_comment_attachment_meta(owner, repo, issue_number)
        meta_changed = False

        token = ""
        try:
            from src.domains.mgmt.public import get_gitcode_token
            token = get_gitcode_token(repo_key=repo_key) or ""
        except Exception:
            token = ""
        if not token:
            result["failed"] = [
                _comment_attachment_failed(owner, repo, p, "no repo token") for p in pairs]
            return result

        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(repo_key, token)
        for p in pairs:
            meta_key = "\x00".join((p["comment_id"], p["file_key"], p["original_name"]))
            entry = entries.get(meta_key) if isinstance(entries.get(meta_key), dict) else {}
            outcome = _transfer_comment_attachment(
                client, owner, repo, issue_number, p, existing, entry)
            if outcome.get("failed") is not None:
                result["failed"].append(outcome["failed"])
            elif outcome.get("ok") is not None:
                entries[meta_key] = outcome["entry"]
                meta_changed = True
                result["ok"].append(outcome["ok"])
        if meta_changed:
            _save_comment_attachment_meta(owner, repo, issue_number, entries)
        # 架构闸 C3（Issue #5316）：转存结果补审计留痕——复用统一 log_audit 入口
        # （与 issue_status_failed_backfill 同款局部 import 形态），成功/失败逐项可追溯。
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_comment_attachment_transfer",
                      detail={
                          "repo_key": repo_key,
                          "issue_number": str(issue_number),
                          "ok": [{"comment_id": it.get("comment_id", ""),
                                  "file_key": it.get("file_key", ""),
                                  "filename": it.get("filename", ""),
                                  "size": it.get("size", 0)} for it in result["ok"]],
                          "failed": [{"comment_id": it.get("comment_id", ""),
                                      "file_key": it.get("file_key", ""),
                                      "url": it.get("url", ""),
                                      "reason": str(it.get("reason", ""))}
                                     for it in result["failed"]],
                          "error": str(result.get("error") or ""),
                      })
        except Exception as _ae:
            log.warning(f"comment attachment transfer audit failed: {_ae}")
    except Exception as e:
        result["error"] = str(e)
        log.warning(f"_collect_issue_comment_file_attachments failed: "
                    f"{owner}/{repo}/{issue_number} -> {e}")
    return result


def _comment_attachment_failure_receipt(owner: str, repo: str, issue_number,
                                        repo_key: str, result: dict) -> None:
    """Issue #5316 Spec#1：失败落事件记录 + 向 Issue 评论回执（幂等，不重复刷屏）。

    事件以 (issue + 失败指纹) 为幂等键；仅在新写入事件时回评，已记录过则跳过。
    """
    import hashlib
    import json as _json
    failed = list(result.get("failed") or [])
    err = str(result.get("error") or "")
    if not failed and not err:
        return
    # 指纹只取稳定字段（url/comment_id/reason），排除会随生成时间变化的 proxy 签名。
    fp_src = _json.dumps(
        [{"url": f.get("url", ""), "comment_id": f.get("comment_id", ""),
          "reason": f.get("reason", "")} for f in failed] + [err],
        ensure_ascii=False, sort_keys=True)
    fp = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
    idem = f"comment-attachment-receipt:{issue_number}:{fp}"
    try:
        from src.domains.runtime.event_store import append_event
        seq = append_event(
            repo_key=repo_key, event_type="comment_attachment_receipt",
            title="评论附件转存失败回执", issue_id=f"#{issue_number}",
            source="platform", actor="grape_bot",
            summary=f"{len(failed)} 个评论附件转存失败",
            payload={"failed": failed, "collect_error": err},
            status="completed", idempotency_key=idem)
    except Exception as e:
        log.warning(f"comment attachment receipt event failed {owner}/{repo}/"
                    f"#{issue_number}: {e}")
        return
    if seq <= 0:
        # 已记录过（负 seq=幂等命中）或写入失败 → 不重复回评。
        return
    try:
        from src.domains.mgmt.public import get_gitcode_token
        from src.domains.runtime.vcs.api_client import create_client
        token = get_gitcode_token(repo_key=repo_key or f"gitcode:{owner}/{repo}") or ""
        if not token:
            return
        lines = ["[Grape 平台] ⚠️ 评论附件转存失败回执", "",
                 "以下评论附件无法转存，Agent 可能读不到内容，请重新上传或改为粘贴到正文/评论："]
        for f in failed[:20]:
            _u = str(f.get("url") or "")
            if len(_u) > 120:
                _u = _u[:117] + "..."
            lines.append(f"- 评论 {f.get('comment_id') or '-'}：{_u}（原因：{f.get('reason')}）")
            _proxy = f.get("proxy_url") or ""
            if _proxy:
                lines.append(f"  - 临时只读代理（短时有效）：{_proxy}")
        if err:
            lines.append(f"- 采集异常：{err}")
        _num = issue_number
        try:
            _num = int(str(issue_number).lstrip("#"))
        except Exception:
            pass
        create_client(repo_key or f"gitcode:{owner}/{repo}", token).post_issue_comment(
            _num, "\n".join(lines))
        log.info(f"comment attachment receipt posted {owner}/{repo}/#{issue_number} "
                 f"failed={len(failed)}")
    except Exception as e:
        log.warning(f"comment attachment receipt comment failed {owner}/{repo}/"
                    f"#{issue_number}: {e}")


def _collect_issue_comment_files_all(owner: str, repo: str, issue_number,
                                     repo_key: str = "") -> dict:
    """Issue #5316：拉取 Issue 全部评论后聚合转存其非媒体附件（任务装配入口）。

    拉取失败降级为空评论（不阻塞装配）；转存/回执语义见
    `_collect_issue_comment_file_attachments`。
    """
    comments: list = []
    try:
        from src.domains.mgmt.public import get_gitcode_token
        from src.domains.runtime.vcs.api_client import create_client
        token = get_gitcode_token(repo_key=repo_key) or ""
        if token:
            _num = issue_number
            try:
                _num = int(str(issue_number).lstrip("#"))
            except Exception:
                pass
            comments = create_client(repo_key, token).list_issue_comments(_num) or []
    except Exception as e:
        log.warning(f"list comments for attachments failed: "
                    f"{owner}/{repo}/{issue_number} -> {e}")
        comments = []
    result = _collect_issue_comment_file_attachments(owner, repo, issue_number, comments, repo_key)
    try:
        _comment_attachment_failure_receipt(
            owner, repo, issue_number, repo_key or f"gitcode:{owner}/{repo}", result)
    except Exception as e:
        log.warning(f"comment attachment receipt failed {owner}/{repo}/#{issue_number}: {e}")
    return result

"""需求中心（Issues Center）领域逻辑（issues_center）。

从 src/domains/runtime/routes/tasks.py 拆分（tasks-module-refactor-and-task-id-disambiguation-design.md）：
- issue 建档/状态流转/VCS 创建/附件/任务对话/平台映射/需求列表查询等「需求中心」领域函数集中于此，
- routes/tasks.py 只保留「执行实例」动作（complete/current），其他路由与业务模块均从本模块导入，
- 本模块为叶子：**不得 import routes.tasks / routes.issues**（防环形依赖）。
"""

# Issue #1748 补充：平台自动转存媒体的文件名形态——#315 = user-image-<n>.<ext>；
# #1748 = <uuid32>.<媒体扩展名>（UUID 命名由 spec 约定）。
# Issue #5316：评论非媒体附件 = user-comment-attachment-<comment_id>-<file_key>-<name>.<ext>。
# 只回收这几类自动转存文件，用户手工上传的附件一律保留。
_AUTO_TRANSFER_PREFIXES = ("user-image-", "user-attachment-", "user-comment-attachment-")

# Issue #4238：可取消集合与「人工处置可恢复」同源（含 failed）。
_CANCELLABLE_ISSUE_STATUSES = RESUMABLE_ISSUE_STATUSES
