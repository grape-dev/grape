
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

from src.domains.runtime.db_read import runtime_read
from src.domains.runtime.search_policy import is_search_timeout_error as _is_search_timeout_error
from src.domains.runtime import issues_center_repo as _issue_repo
from src.domains.runtime.text_integrity import assert_text_integrity

from src.kernel import task_conversation_metrics
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
from src.api.pipeline_constants import (
    DEDUP_TERMINAL_ISSUE_STATUSES, DEDUP_TERMINAL_TASK_STATUSES,
    FAILED_ISSUE_STATUS, MANUAL_ISSUE_STAGE, MARKABLE_PAUSE_STATUSES, NON_PIPELINE_EVENT_TYPES, PAUSED_ISSUE_STATUSES, RESUMABLE_ISSUE_STATUSES)
from src.domains.runtime.im.notify import PR_TITLE_FIELDS_MAX as _NOTIFY_PR_TITLE_FIELDS_MAX

_PROGRESS_SOURCE_STATUSES = (
    "active", "processing", "awaiting_input", "pending_review", FAILED_ISSUE_STATUS)

CONFIRMABLE_ISSUE_STATUSES = tuple(
    s for s in RESUMABLE_ISSUE_STATUSES if s != FAILED_ISSUE_STATUS)
_DONE_STAGE_INCONSISTENT_STATUSES = ("pending_review",) + tuple(PAUSED_ISSUE_STATUSES)
_RESUME_FALLBACK_STAGES = ("awaiting_input", "pending_review", "done")
_PROGRESS_SOURCE_SQL = ",".join(f"'{s}'" for s in _PROGRESS_SOURCE_STATUSES)
_FINALIZE_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES if s != "pending_review")
_FINALIZE_SOURCE_SQL = ",".join(f"'{s}'" for s in _FINALIZE_SOURCE_STATUSES)
_ACTIVE_OR_FAILED_SQL = f"'active','processing','{FAILED_ISSUE_STATUS}'"
_FINALIZE_REVIEW_SUMMARY_MAX_CHARS = 200
_PR_MERGED_WRITEBACK_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES
    if s in ("active", "processing"))
_ISSUE_TERMINAL_STATUSES = ("completed", "cancelled")


class _OwnedCursor:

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

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("runtime"):
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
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


def resolve_issue_card_ids(repo_key: str, issue_number, *,
                           propagate_errors: bool = False) -> dict:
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
    按异常分类留痕（结构缺失 ERROR、其它查询异常 WARNING）并返回与「无行」相同的
    三态空结果——重复行检测信号仅在查询成功时成立，DB 故障不会升级为调用方 500
    （读侧诊断路径 fail-open）。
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
        from src.kernel import issue_id_resolve_metrics as _issue_id_metrics
        _msg = f"resolve_issue_card_ids: query failed repo={rk} issue_number={issue_number}: {e}"
        _issue_id_metrics.report_exception(log, e, _msg)
        if propagate_errors:
            raise
        return {"issue_id": None, "duplicate_card_count": 0, "duplicate_card_ids": []}
    if not rows:
        return {"issue_id": None, "duplicate_card_count": 0, "duplicate_card_ids": []}
    return {
        "issue_id": rows[0],
        "duplicate_card_count": len(rows) - 1,
        "duplicate_card_ids": list(rows[1:]),
    }

def _require_session_repo_token(request: Request, repo_key: str, *, scene=None) -> dict:
    from src.kernel.auth_sdk.auth_token import verify_session_token
    from src.kernel.scene_policy import Scene, decide

    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    if not token:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需会话 token（tk_）"})
    info = verify_session_token(token)
    if not info:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "会话 token 无效"})

    def _visible(target: str) -> bool:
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
    issue_number: int | str = 0

    @field_validator("questions", mode="before")
    @classmethod
    def _normalize_questions(cls, v):
        return normalize_awaiting_questions(v)

class TaskPendingReviewBody(BaseModel):
    review_points: str = ""
    references: str = ""
    scene_id: str = ""
    pr_number: int = 0

class TaskCloseBody(BaseModel):
    repo_key: str = ""
    issue_number: int | str = 0

_ATTRIBUTION_NEG_TTL_SEC = 60.0
_ATTRIBUTION_POS_TTL_SEC = 300.0
_ATTRIBUTION_CACHE_MAX = max(1, int(os.environ.get("GRAPE_ATTRIBUTION_CACHE_MAX", "4096")))
_ATTRIBUTION_CACHE_LOCK = threading.Lock()
_ATTRIBUTION_POS: dict[tuple, tuple] = {}
_ATTRIBUTION_NEG: dict[tuple, float] = {}


def _attribution_cache_key(provider: str, login: str, repo_key: str = "") -> tuple:
    return (str(provider or "").lower(), str(login or "").strip().lower(),
            str(repo_key or "").strip().lower())


def _attribution_cache_lookup(key: tuple) -> tuple[str, object, str]:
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
    with _ATTRIBUTION_CACHE_LOCK:
        _ATTRIBUTION_POS.clear()
        _ATTRIBUTION_NEG.clear()


def _attribution_provider(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import parse_repo_key

        return (parse_repo_key(repo_key or "")[0] or "").strip().lower()
    except Exception:
        return ""


def _normalize_attribution_login(login: str) -> str:
    return str(login or "").strip().lower()


def _record_attribution(outcome: str, provider: str, repo_key: str) -> None:
    try:
        from src.kernel import user_attribution_metrics as _metrics

        _metrics.record(outcome, provider, repo_key)
    except Exception as _e:
        log.debug(f"_get_user_id_by_gitcode: attribution metric skipped: {_e}")


def _bot_actor_user_id(provider: str, login: str, repo_key: str):
    _login = str(login or "").strip().lower()
    if not _login:
        return None
    try:
        from src.domains.mgmt import public as _mgmt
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
        except Exception as _ge:
            log.debug(f"_get_user_id_by_gitcode: global bot names unavailable: {_ge}")
        for _name in _names:
            if not _name or str(_name).strip().lower() != _login:
                continue
            _uid = _mgmt.account_id_by_username_valid_any(_name)
            if str(_uid or "").strip() not in ("", "0", "None"):
                return _uid
        return None
    except Exception as _e:
        log.warning(f"_get_user_id_by_gitcode: bot actor resolution failed "
                    f"(user={login!r}, repo={repo_key!r}): {_e}")
        return None


def _claim_attribution_history(provider: str, login: str, repo_key: str, uid) -> None:
    try:
        from src.domains.mgmt.public import (backfill_from_pending,
                                             has_pending_attribution_any)

        if not has_pending_attribution_any(provider, login):
            return
        _filled = backfill_from_pending(uid, provider, login)
        _record_attribution("pending_claim", provider, repo_key)
        log.info(f"_get_user_id_by_gitcode: pending attribution claimed "
                 f"(user_id={uid}, login={login!r}, repo={repo_key!r}, backfilled={_filled})")
    except Exception as _e:
        log.warning(f"_get_user_id_by_gitcode: pending attribution claim failed "
                    f"(login={login!r}, repo={repo_key!r}): {_e}")


def _attribution_hit(key: tuple, uid, outcome: str, provider: str,
                     repo_key: str, login: str):
    _attribution_cache_store_hit(key, uid, outcome)
    _record_attribution(outcome, provider, repo_key)
    _claim_attribution_history(provider, login, repo_key, uid)
    return uid


def _attribution_identity_lookup(provider: str, norm: str, login: str):
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login
        for _probe in (norm, login) if norm != login else (norm,):
            _uid = resolve_user_id_by_platform_login(provider, _probe)
            if _uid:
                return _uid
    except Exception as _e:
        log.warning(f"_get_user_id_by_gitcode: identity-first resolution failed "
                    f"(user={norm!r}, provider={provider!r}), falling back to um: {_e}")
    return None


def _attribution_um_lookup(provider: str, norm: str, login: str, repo_key: str):
    try:
        from src.kernel.repo_key import um_column_for_provider
        from src.domains.mgmt import public as _mgmt_public_um
        _col = um_column_for_provider(provider)
        if not _col:
            log.warning(f"_get_user_id_by_gitcode: provider has no um column, skip um fallback "
                        f"(user={norm!r}, provider={provider!r}, repo={repo_key!r})")
            return None, False
        for _probe in (norm, login) if norm != login else (norm,):
            _uid = _mgmt_public_um.mapping_user_id_preferring_account(_col, _probe)
            if _uid is None:
                _uid = _mgmt_public_um.mapping_user_id_by_column(_col, _probe)
            if _uid is not None:
                return _uid, False
        return None, False
    except Exception as e:
        _record_attribution("other", provider, repo_key)
        log.warning(f"_get_user_id_by_gitcode: attribution query failed "
                    f"(true failure, NOT recorded as unmapped): login='{norm}', "
                    f"provider={provider!r}, repo={repo_key!r}: {e}")
        return None, True


def _attribution_pat_lookup(provider: str, norm: str, login: str):
    try:
        from src.domains.mgmt.public import resolve_user_id_by_pat_login
        for _probe in (norm, login) if norm != login else (norm,):
            _uid = resolve_user_id_by_pat_login(provider, _probe)
            if _uid:
                return _uid
    except Exception as _e:
        log.warning(f"_get_user_id_by_gitcode: pat credential lookup failed "
                    f"(user={norm!r}, provider={provider!r}): {_e}")
    return None


def _attribution_record_miss(key: tuple, provider: str, norm: str, repo_key: str) -> None:
    _attribution_cache_store_miss(key)
    _record_attribution("miss", provider, repo_key)
    try:
        from src.domains.mgmt.public import upsert_attribution_pending
        upsert_attribution_pending(provider, norm, repo_key)
    except Exception as _e:
        log.warning(f"_get_user_id_by_gitcode: pending ledger write failed "
                    f"(user={norm!r}, repo={repo_key!r}): {_e}")
    log.warning(f"_get_user_id_by_gitcode: gitcode_user='{norm}' not found in unified_user_mapping "
                f"— explicit unknown (unmapped login, not a query failure; provider={provider!r}, "
                f"repo={repo_key!r}); user_id will be 0, recorded in attribution_pending")


def _get_user_id_by_gitcode(gitcode_user: str, repo_key: str = "") -> int | None:
    if not gitcode_user:
        return None
    _login = str(gitcode_user).strip()
    if not _login:
        return None
    _norm = _normalize_attribution_login(_login)
    _provider = _attribution_provider(repo_key)
    _key = _attribution_cache_key(_provider, _norm, repo_key)

    _state, _cached_uid, _cached_outcome = _attribution_cache_lookup(_key)
    if _state == "pos":
        _record_attribution(_cached_outcome, _provider, repo_key)
        return _cached_uid
    if _state == "neg":
        _record_attribution("miss", _provider, repo_key)
        return None

    _uid = _attribution_identity_lookup(_provider, _norm, _login)
    if _uid:
        return _attribution_hit(_key, _uid, "identity_hit", _provider, repo_key, _norm)

    _uid, _failed = _attribution_um_lookup(_provider, _norm, _login, repo_key)
    if _uid is not None:
        return _attribution_hit(_key, _uid, "um_hit", _provider, repo_key, _norm)
    if _failed:
        return None

    _bot_uid = _bot_actor_user_id(_provider, _norm, repo_key)
    if _bot_uid is not None:
        return _attribution_hit(_key, _bot_uid, "bot_hit", _provider, repo_key, _norm)

    _pat_uid = _attribution_pat_lookup(_provider, _norm, _login)
    if _pat_uid:
        return _attribution_hit(_key, _pat_uid, "identity_hit", _provider, repo_key, _norm)

    _attribution_record_miss(_key, _provider, _norm, repo_key)
    return None


def _get_feishu_open_id(gitcode_user: str, repo_key: str = "") -> str:
    from src.domains.runtime.im.channel_directory import resolve_open_id_for_login
    return resolve_open_id_for_login(gitcode_user, repo_key)


def _get_feishu_open_id_by_user_id(user_id: str) -> str:
    from src.domains.runtime.im.channel_directory import resolve_open_id_by_user
    return resolve_open_id_by_user(user_id)

def _get_gitcode_user_by_user_id(user_id, read_only: bool = False) -> str:
    uid = str(user_id or "")
    if uid in ("", "0", "None"):
        return ""
    try:
        from src.domains.mgmt import public as _mgmt_public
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
    try:
        from src.domains.mgmt import public as _mgmt_public_login
        if read_only:
            return _mgmt_public_login.platform_login_by_user_id_any_read(uid)
        return _mgmt_public_login.platform_login_by_user_id_any(uid)
    except Exception as e:
        log.warning(f"_get_gitcode_user_by_user_id({uid}) failed: {e}")
        return ""

_SYNTHETIC_STAGE = SYNTHETIC_CARD_STAGE
_is_synthetic_ident = is_synthetic_card_ident
_synthetic_kind = synthetic_card_kind


def _stage_for_new_card(repo_key: str, issue_number, current_stage: str | None = None) -> str:
    if _is_synthetic_ident(issue_number):
        return _SYNTHETIC_STAGE
    if current_stage is None:
        try:
            from src.api.session_store import get_issue_stage
            _st = get_issue_stage(repo_key, f"#{issue_number}") or {}
            current_stage = str(_st.get("stage") or "").strip()
        except Exception as _e:
            log.debug(f"_stage_for_new_card: stage lookup skipped ({repo_key}#{issue_number}): {_e}")
            current_stage = ""
    return card_stage_for_new_issue(issue_number, current_stage)


def _ensure_assignee_task_card(user_id: str, assignee: str, repo_key: str, issue_number: int,
                               title: str, task_description: str) -> int | None:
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
        try:
            from src.domains.mgmt import public as _mgmt_public_cb
            _uid_cb = str(user_id or "").strip()
            _cb = ""
            if _uid_cb not in ("", "0"):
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
    if repo_key:
        from src.domains.mgmt.public import get_org_id_by_repo_key
        org_id = get_org_id_by_repo_key(repo_key) or ""
        return "" if str(org_id) == "0" else str(org_id)
    return explicit_org or ""


def ensure_issue_task(repo_key: str, issue_number: int, title: str = "",
                      description: str = "", assignee: str = "",
                      event_type: str = "",
                      subtask_mode: int = -1,
                      sender: str = "",
                      org_id: str = "",
                      owner_user_id: str = "",
                      creator: str = "",
                      no_dispatch: bool | None = None,
                      return_created: bool = False) -> "int | None | tuple[int | None, bool]":
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    from src.kernel.db_errors import duplicate_key
    repo_key = to_repo_key(repo_key)
    try:
        owner = split_owner_repo(repo_key)[0] or ""
    except Exception:
        owner = ""
    _stage_info = None
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
    except Exception:
        _stage_info = None
    if not assignee and _stage_info and _stage_info.get("assignee"):
        assignee = _stage_info["assignee"]
    if not assignee:
        if sender:
            assignee = sender
        else:
            assignee = owner or ""
            if owner:
                log.warning(f"ensure_issue_task: no assignee/sender for #{issue_number} repo={repo_key}, fallback to owner '{owner}'")
    target = assignee or owner or ""
    user_id = owner_user_id if str(owner_user_id or "") not in ("", "0") else (_get_user_id_by_gitcode(target, repo_key) if target else 0)
    if user_id is None:
        user_id = 0
    from src.domains.mgmt.public import get_org_id_by_repo_key
    _repo_org = get_org_id_by_repo_key(repo_key) or ""
    if org_id and org_id != _repo_org:
        log.warning(f"ensure_issue_task: org drift rejected repo={repo_key} issue=#{issue_number} "
                    f"passed_org={org_id} → repo_org={_repo_org}")
    org_id = _repo_org
    _created_new = False
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT id, conversation_id, status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, issue_number)
        )
        row = c.fetchone()
        if not row:
            if not title:
                title = _get_issue_title(repo_key, issue_number)
            if not description:
                description = f"{event_type or 'Issue'}：请在任务中心查看并处理。"
            _subtask_val = subtask_mode if subtask_mode >= 0 else _get_issue_subtask_mode(repo_key, issue_number)
            _parent_val = _get_issue_parent(repo_key, issue_number)
            _created_by_insert = (creator or "").strip() or (sender or "").strip()
            try:
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, org_id, created_by, no_dispatch) "
                    "VALUES (?,?,?,?,?,?,'active',?,?,?,?,?,?,?)",
                    (user_id, target, repo_key, issue_number, title, description,
                     _stage_for_new_card(repo_key, issue_number,
                                         str((_stage_info or {}).get("stage") or "").strip()),
                     _subtask_val, _parent_val, _get_issue_parent_id(repo_key, issue_number), org_id,
                     _created_by_insert, 1 if no_dispatch else 0)
                )
            except Exception as _exc:
                _rt_db.rollback()
                if not duplicate_key(_exc):
                    raise
                c = _rt_db.cursor()
                c.execute(
                    "SELECT id, conversation_id, status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                    (repo_key, issue_number)
                )
                row = c.fetchone()
                if not row:
                    raise HTTPException(status_code=409, detail={
                        "code": 409, "error_code": "issue_already_exists",
                        "issue_number": issue_number,
                        "message": f"Issue #{issue_number} 已存在，但本地任务暂不可读，请稍后重试",
                    })
            else:
                _rt_db.commit()
                task_id = c.lastrowid
                linked = None
                _created_new = True
        if row:
            task_id = row[0]
            linked = row[1]
            _cur_st = row[2] or ""
            if org_id:
                c.execute(
                    "UPDATE issue SET org_id=? WHERE id=? AND (org_id IS NULL OR org_id != ?)",
                    (org_id, task_id, org_id))
            if _cur_st == "cancelled":
                log.info(f"ensure_issue_task: keep cancelled issue #{issue_number} repo={repo_key} "
                         f"(late event must not revive; resume endpoint only)")
            elif _cur_st == "failed":
                log.info(f"ensure_issue_task: keep failed issue #{issue_number} repo={repo_key} "
                         f"(late event must not revive; redispatch/resume only)")
            elif _cur_st == "awaiting_input":
                # Issue #7658：等待人工输入的卡片不因普通事件回流被重新武装为 active；
                # 真实回复已在接入层恢复为 processing，其余外部评论只在会话内留痕。
                log.info(f"ensure_issue_task: keep awaiting_input issue #{issue_number} "
                         f"repo={repo_key} (no ordinary event re-arm)")
            elif _cur_st not in ("active", "processing", "pending_review"):
                c.execute("UPDATE issue SET status='active', completed_reason=NULL, completed_at=NULL WHERE id=?",
                          (task_id,))
            if title:
                c.execute("UPDATE issue SET title=? WHERE id=?", (title, task_id))
            if subtask_mode >= 0:
                c.execute("UPDATE issue SET is_subtask_mode=? WHERE id=?", (subtask_mode, task_id))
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
            _DEFAULT_OWNER_UID = 1
            if (str(user_id or "").strip() not in ("", "0")
                    and _existing_user_id in ("", "0", str(_DEFAULT_OWNER_UID))
                    and _existing_user_id != str(user_id).strip()):
                c.execute("UPDATE issue SET user_id=? WHERE id=?", (user_id, task_id))
                log.info(f"ensure_issue_task: ownership calibrated issue #{issue_number} "
                         f"user_id {_existing_user_id}->{user_id}")
            if target and target != _existing_assignee:
                _resolved_uid = str(user_id or "").strip()
                _preserve_uid = user_id if _resolved_uid not in ("", "0") else (_existing_user_id or "0")
                c.execute("UPDATE issue SET assignee=?, user_id=? WHERE id=?", (target, _preserve_uid, task_id))
                try:
                    _close_other_assignee_tasks(repo_key, issue_number, keep_assignee=target)
                except Exception:
                    pass
            _creator_val = (creator or "").strip() or (sender or "").strip()
            if _creator_val:
                c.execute(
                    "UPDATE issue SET created_by=? WHERE id=? AND (created_by IS NULL OR created_by='')",
                    (_creator_val, task_id))
            if no_dispatch is not None:
                c.execute("UPDATE issue SET no_dispatch=? WHERE id=?",
                          (1 if no_dispatch else 0, task_id))
            _rt_db.commit()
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
    if title or description:
        try:
            from src.domains.runtime.issue_intake import attach_process_followup
            attach_process_followup(
                repo_key, issue_number, title or "", description or "")
        except (RuntimeError, ValueError, TypeError, OSError) as _af_e:
            log.warning(f"ensure_issue_task: process followup attach skipped "
                        f"{repo_key}#{issue_number}: {_af_e}")
    return (task_id, _created_new) if return_created else task_id

def close_issue_tasks(repo_key: str, issue_number: int) -> int:
    from src.kernel.repo_key import to_repo_key
    from src.api.session_store import get_issue_stage, set_issue_stage
    repo_key = to_repo_key(repo_key)
    _issue_id = f"#{issue_number}"
    _stage_info = get_issue_stage(repo_key, _issue_id)
    _stage = (_stage_info or {}).get("stage", "") if _stage_info else ""
    _stage_owner = ((_stage_info or {}).get("owner_agent") or "").strip().lower()

    _promoted_review = 0
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running') LIMIT 1",
            (repo_key, _issue_id))
        _has_running = c.fetchone() is not None

        if _stage == "done" and _stage_owner in ("user", "admin"):
            c.execute(
                "UPDATE issue SET status='completed', completed_reason='issue_closed', completed_at=datetime('now') "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_PROGRESS_SOURCE_SQL})",
                (repo_key, issue_number)
            )
        elif _stage == "done":
            log.info(f"close_issue_tasks: stage=done by '{_stage_owner or 'unknown'}' is not "
                     f"human-driven, downgrade {repo_key}/#{issue_number} to pending_review")
            set_issue_stage(repo_key, _issue_id, "pending_review", "pipeline")
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number)
            )
        elif _stage == "pending_review":
            c.execute(
                "UPDATE issue SET status='pending_review' "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number)
            )
            _promoted_review = c.rowcount
        elif not _has_running:
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_ACTIVE_OR_FAILED_SQL})",
                (repo_key, issue_number)
            )
            _promoted_review = c.rowcount
            set_issue_stage(repo_key, _issue_id, "pending_review", "issue_closed")
        _rt_db.commit()
        _affected = c.rowcount
    if _promoted_review > 0:
        maybe_notify_review_point_status(
            repo_key, issue_number, "pending_review",
            "VCS Issue 已关闭，关联任务转入待审核，请确认是否完结")
    return _affected

def _close_other_assignee_tasks(repo_key: str, issue_number: int, keep_assignee: str) -> int:
    return 0

def _close_issue_tasks_bot_takeover(repo_key: str, issue_number: int) -> int:
    """bot 接管收尾：活跃 issue 无 running agent 时转 pending_review。

    stage 已为 pending_review 时保持；stage=done 时不修改；有 agent 在 running 时
    不修改，等 agent 完成后再判定。锁内先提交 UPDATE 释放行锁，再退出 db_lock：
    set_issue_stage 走 runtime/public 的另一条连接对同一 issue 行二次写，锁内未提交时
    会等 innodb_lock_wait_timeout=50 两次且全程持进程锁；阶段推进因此在 db_lock 之外执行。
    """
    from src.api.session_store import get_issue_stage, set_issue_stage
    _issue_id = f"#{issue_number}"
    _stage_info = get_issue_stage(repo_key, _issue_id)
    _stage = (_stage_info or {}).get("stage", "") if _stage_info else ""

    _promoted_review = 0
    _promoted_stage = False
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running') LIMIT 1",
            (repo_key, _issue_id))
        _has_running = c.fetchone() is not None

        if _stage == "done":
            return 0
        elif _stage == "pending_review":
            c.execute(
                "UPDATE issue SET status='pending_review' "
                "WHERE repo_key=? AND issue_number=? AND status='active'",
                (repo_key, issue_number))
            _promoted_review = c.rowcount
        elif not _has_running:
            c.execute(
                "UPDATE issue SET status='pending_review', completed_reason=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_ACTIVE_OR_FAILED_SQL})",
                (repo_key, issue_number))
            _promoted_review = c.rowcount
            _promoted_stage = True
        _rt_db.commit()
        _affected = c.rowcount
    if _promoted_stage:
        set_issue_stage(repo_key, _issue_id, "pending_review", "bot_takeover")
    if _promoted_review > 0:
        maybe_notify_review_point_status(
            repo_key, issue_number, "pending_review",
            "任务已被 bot 接管并转入待审核，请确认后续处理方式")
    return _affected


TERMINAL_DELIVERY_SUPPRESS_REASON = "terminal_delivery_suppressed"
# cancelled 重新激活的独立抑制理由：VCS Issue 已关闭但无 merged PR（非交付终态），
# 与派发门禁 issue_closed 同口径拒绝，避免平台状态翻回 processing 后与仓库态漂移。
ISSUE_CLOSED_SUPPRESS_REASON = "issue_closed"


def _issue_has_merged_pr(repo_key: str, issue_number) -> bool:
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
    try:
        if not _issue_has_merged_pr(repo_key, issue_number):
            return False
        return _issue_repo_state_closed(repo_key, issue_number)
    except Exception as _e:
        log.warning(f"terminal-check failed {repo_key}/#{issue_number}: {_e}")
        return False


def _issue_has_active_tasks(cursor, repo_key: str, issue_number) -> bool:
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
    try:
        return max(1, int(os.environ.get("GRAPE_PR_MERGED_RECHECK_DELAY", "30")))
    except Exception:
        return 30


def _pr_merged_recheck_max_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_PR_MERGED_RECHECK_MAX_ATTEMPTS", "10")))
    except Exception:
        return 10


def _notify_pr_merged_recheck_gave_up(repo_key: str, num, pr_number=0,
                                      attempts: int = 0) -> bool:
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


_RESUME_STAGE_SENTINELS = ("", "bot_takeover", "issue_closed", "pending_review", "done")

def _resume_stage(owner_agent: str) -> str:
    _owner = (owner_agent or "").strip()
    return "issue" if _owner in _RESUME_STAGE_SENTINELS else _owner

def _resume_stage_target(owner_agent: str) -> tuple[str, str]:
    _owner = (owner_agent or "").strip()
    return _resume_stage(_owner), _owner

def _reconcile_fetch_candidates(limit: int, repo_key: str) -> list:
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
    except Exception as e:
        log.warning(f"reconcile done-stage inconsistency: read failed: {e}")
        return []


def _reconcile_check_row(repo_key: str, issue_number: int) -> tuple[str, str] | None:
    try:
        with runtime_read(_rt_db) as c:
            c.execute(
                "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _current = c.fetchone()
    except Exception as e:
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"recheck failed: {e}")
        return None
    return ((_current[0] if _current else "") or "").strip(), \
           ((_current[1] if _current else "") or "").strip()


def _reconcile_write_and_verify(repo_key: str, issue_number: int,
                                target: str, owner: str) -> bool:
    from src.api.session_store import set_issue_stage
    try:
        set_issue_stage(repo_key, f"#{issue_number}", target, owner)
    except Exception as e:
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
    except Exception as e:
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"readback failed: {e}")
        return False
    if _written != target:
        log.warning(f"reconcile done-stage inconsistency: {repo_key}/#{issue_number} "
                    f"stage write did not apply (want={target}, got={_written or 'empty'})")
        return False
    return True


def reconcile_done_stage_inconsistency(limit: int = 500, repo_key: str = "") -> int:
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


_CLOSED_FOLLOWUP_RESUME_STATUSES = (
    "awaiting_input", "pending_review", "completed", FAILED_ISSUE_STATUS,
)


def resume_issue_for_closed_followup(repo_key: str, issue_number,
                                     followup_source: str = "") -> bool:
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
    except Exception as exc:
        log.warning(f"resume closed-followup failed {repo_key}/#{num}: {exc}")
        return False

_PENDING_REVIEW_SOURCE_STATUSES = _FINALIZE_SOURCE_STATUSES

_PENDING_REVIEW_SNAPSHOT_SET = "review_points=?, review_refs=?"


def _set_issue_pending_review_with_prior(repo_key: str, issue_number: int,
                                         review_points: str = "",
                                         references: str = "") -> tuple[str, str, bool]:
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
    _, _, _changed = _set_issue_pending_review_with_prior(
        repo_key, issue_number, review_points, references)
    return _changed


def register_issue_review_points(repo_key: str, issue_number: int,
                                 review_points: str = "",
                                 references: str = "") -> tuple[str, str, bool]:
    """只登记审核点内容，不改变 issue 的 status/stage/owner（Issue #7223）。

    与 ``_set_issue_pending_review_with_prior`` 的区别：那条路径是 review 决策入口，
    会把处理中状态推进到 ``pending_review``；本函数只刷新 ``review_points`` /
    ``review_refs`` 快照，供非当前待审核节点 owner 的审查参与方登记质疑。

    返回 ``(prior_status, status, changed)``，语义与置位函数同源：非可审查状态
    （completed/cancelled 等）与内容等价重复调用均返回 ``changed=False`` 且零写入。
    """
    _content = (review_points or "").strip()
    _refs = (references or "").strip()
    _prior = ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT status, review_points, review_refs FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, issue_number))
            _row = c.fetchone()
            if not _row:
                return "", "", False
            _prior = ((_row[0] or "") or "").strip()
            if _prior not in _PROGRESS_SOURCE_STATUSES:
                return _prior, _prior, False
            _stored = ((_row[1] if _row[1] is not None else "") or "").strip()
            _stored_refs = ((_row[2] if _row[2] is not None else "") or "").strip()
            if _stored == _content and _stored_refs == _refs:
                return _prior, _prior, False
            c.execute(
                "UPDATE issue SET " + _PENDING_REVIEW_SNAPSHOT_SET +
                " WHERE repo_key=? AND issue_number=? AND status=?",
                (_content, _refs, repo_key, issue_number, _prior))
            _wrote = c.rowcount
            _rt_db.commit()
            _status = _read_issue_status(repo_key, issue_number, c=c)
        _changed = _wrote > 0
        if _changed:
            log.info(f"Issue review points registered: {repo_key}/#{issue_number} "
                     f"prior={_prior} changed={_changed}")
        return _prior, _status, _changed
    except Exception as _e:
        log.warning(f"register issue review points failed {repo_key}/#{issue_number}: {_e}")
        return _prior, _prior, False


def ensure_pr_subscription_card(repo_key: str, issue_number, scene_id: str = "",
                                title: str = "", user_id=0, assignee: str = "") -> dict | None:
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
# - cancelled（Issue #7655）：平台补偿置终态后仍可重新激活回 processing；交付终态
#   （PR merged + Issue closed）由 reactivate 入口单独抑制，不在此矩阵一刀切。
_TASK_STATUS_FLOWS = {
    "active": ("processing", "awaiting_input", "pending_review", "cancelled", FAILED_ISSUE_STATUS),
    "processing": ("awaiting_input", "pending_review", "completed", "cancelled", "active", FAILED_ISSUE_STATUS),
    "awaiting_input": ("processing", "pending_review", "cancelled"),
    "pending_review": ("processing", "awaiting_input", "completed", "cancelled"),
    "completed": ("pending_review",),
    "cancelled": ("active", "processing"),
    # failed 为可恢复终态：可回到 processing（重派/恢复）、cancelled（人工取消）
    # 或 pending_review（迟到审核点结算）；禁止直接 completed。
    FAILED_ISSUE_STATUS: ("processing", "cancelled", "pending_review"),
}



def _record_issue_status_transition(repo_key: str, issue_number: int,
                                    prev_status: str, new_status: str,
                                    *, action: str, actor: str = "",
                                    reason: str = "") -> None:
    """记录 Issue 状态迁移/恢复审计（Issue #7539，best-effort）。

    写 ``admin_action`` 非流水线事件：payload 必带 ``prev_status``/``actor``/``reason``，
    供审计还原；失败仅告警，不回滚已落地的状态变更。
    """
    try:
        from datetime import timezone
        from src.domains.runtime.event_store import append_event
        _actor = (actor or "").strip() or "system"
        _reason = (reason or "").strip()
        _ts = datetime.now(timezone.utc).isoformat()
        append_event(
            repo_key=repo_key,
            event_type="admin_action",
            title=f"Issue status transition: #{issue_number} {prev_status} -> {new_status}",
            issue_id=f"#{issue_number}",
            agent_type=_actor,
            source="agent",
            actor=_actor,
            summary=(f"{_actor} {action}: Issue #{issue_number} {prev_status} -> {new_status}"
                     + (f"（reason={_reason}）" if _reason else "")),
            payload={
                "action": action,
                "prev_status": prev_status,
                "new_status": new_status,
                "status": new_status,
                "actor": _actor,
                "reason": _reason,
                "time": _ts,
            },
            status="completed",
        )
    except Exception as _e:  # noqa: BLE001 - 审计失败不阻断状态迁移
        log.warning(f"Issue status transition event failed {repo_key}/#{issue_number}: {_e}")


def _transition_issue_status(repo_key: str, issue_number: int, *,
                             issue_id: int = 0,
                             source_statuses: tuple,
                             target_status: str,
                             idempotent_statuses: tuple = (),
                             extra_columns: tuple = (),
                             update_extra_sql: str = "",
                             log_label: str = "Issue status transition") -> dict:
    """查询 → 条件 UPDATE → 回读的唯一实现（Issue #7539）。

    ``source_statuses`` 之外：completed/cancelled → ``terminal_status``；
    ``idempotent_statuses`` 内 → ``already_<status>``；其余 → ``not_transitionable``；
    异常不外抛，返回 ``reason=error``。``row`` 为首行查询结果（id, status, *extra_columns）。
    """
    from src.domains.runtime.awaiting_input import native_issue_key
    num = native_issue_key(issue_number)
    base = {"changed": False, "status": "", "current_status": "",
            "prev_status": "", "reason": "", "row": None}
    if not repo_key or (not num and not int(issue_id or 0)):
        return {**base, "reason": "missing_repo_or_issue"}
    try:
        cols = ", ".join(("id", "status", *extra_columns))
        with db_lock:
            c = _rt_db.cursor()
            if int(issue_id or 0) > 0:
                c.execute(f"SELECT {cols} FROM issue WHERE id=?", (int(issue_id),))
            else:
                c.execute(f"SELECT {cols} FROM issue "
                          "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                          (repo_key, num))
            row = c.fetchone()
            if not row:
                return {**base, "reason": "issue_not_found"}
            row_id, cur_status = row[0], row[1] or ""
            out = {**base, "status": cur_status, "current_status": cur_status,
                   "prev_status": cur_status, "row": row}
            if cur_status in _ISSUE_TERMINAL_STATUSES:
                return {**out, "reason": "terminal_status"}
            if cur_status in idempotent_statuses:
                return {**out, "reason": f"already_{cur_status}"}
            if cur_status not in source_statuses:
                return {**out, "reason": "not_transitionable"}
            placeholders = ",".join("?" for _ in source_statuses)
            c.execute(
                f"UPDATE issue SET status=?{update_extra_sql} "
                f"WHERE id=? AND status IN ({placeholders})",
                (target_status, row_id, *source_statuses))
            changed = c.rowcount > 0
            _rt_db.commit()
            c.execute("SELECT status FROM issue WHERE id=?", (row_id,))
            _r = c.fetchone()
            status = (_r[0] or "") if _r else ""
        if changed:
            return {**out, "changed": True, "status": status or target_status,
                    "current_status": status or target_status, "reason": ""}
        if status in idempotent_statuses:
            rsn = f"already_{status}"
        elif status in _ISSUE_TERMINAL_STATUSES:
            rsn = "terminal_status"
        else:
            rsn = "not_transitionable"
        return {**out, "status": status, "current_status": status, "reason": rsn}
    except Exception as e:  # noqa: BLE001 - 异常落回 reason=error，由路由按 5xx 收口
        log.warning(f"{log_label} failed {repo_key}/#{num}: {e}")
        return {**base, "reason": "error"}
def issue_transition_targets(source_status: str) -> tuple:
    """返回从 ``source_status`` 可合法迁入的目标态（迁移矩阵正向查询）。"""
    return _TASK_STATUS_FLOWS.get(str(source_status or "").strip(), ())


_AWAITING_INPUT_SOURCE_STATUSES = ("active", "processing", "pending_review", FAILED_ISSUE_STATUS)
# reactivate 只承接真正需要回迁的态；active/processing 已在可处理态，按幂等处理。
_REACTIVATABLE_STATUSES = ("active", "awaiting_input", "pending_review", FAILED_ISSUE_STATUS)
_REACTIVATE_IDEMPOTENT_STATUSES = ("active", "processing")


def declare_issue_awaiting_input(repo_key: str, issue_number: int,
                                 questions: object = "", notify: bool = True,
                                 issue_id: int = 0, actor: str = "",
                                 reason: str = "") -> dict:
    """把需要用户判断的等待显式落到既有 ``awaiting_input`` 状态（唯一实现）。

    「提问即进入等待确认」的服务端落点，与 ``POST /api/issues/{id}/awaiting-input``
    **共用同一实现**（Issue #5454 复审 Standards 1/5）：只做 active/processing/failed →
    awaiting_input 的幂等条件更新，不新增状态枚举；真实变更时补齐 ``conversation_id``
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
    - ``not_transitionable``：其余非 active/processing/failed 态，需先按对应流程恢复；
    - ``not_transitionable``：不在合法来源态的其它态（如 failed），需先重新激活任务；
    - ``missing_repo_or_issue`` / ``missing_questions`` / ``issue_not_found`` / ``error``：
      参数或数据缺失（不改状态，不发通知）。
    """
    from src.domains.runtime.awaiting_input import native_issue_key
    num = native_issue_key(issue_number)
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
            _record_issue_status_transition(
                repo_key, num, cur_status, "awaiting_input",
                action="awaiting_input", actor=actor, reason=reason)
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


def _reactivate_cancelled(repo_key: str, issue_number) -> tuple[bool, str]:
    """Issue #7655：``cancelled → processing`` 重新激活（幂等，单源迁移）。

    平台补偿置 cancelled 后任务停在终态，会话级 Agent 无从恢复。这里只翻回可处理
    态（清 completed_reason/completed_at），不自动重派——重跑由 A2A 幂等重放承担，
    避免一次恢复动作凭空消耗引擎。交付终态（PR merged + Issue closed）与 VCS 已
    关闭（无 merged PR，按 issue_closed 口径）都不恢复；抑制/失败理由随返回值
    直接带回，避免外层按终态误判成 terminal_status。
    """
    num = native_issue_number(issue_number)
    if not (repo_key and num not in ("", None)):
        return False, "missing_repo_or_issue"
    if is_issue_delivery_terminal(repo_key, num):
        log.info(f"Issue #{num} reactivate from cancelled suppressed: {repo_key} "
                 f"delivery terminal (PR merged + issue closed)")
        return False, TERMINAL_DELIVERY_SUPPRESS_REASON
    if _issue_repo_state_closed(repo_key, num):
        log.info(f"Issue #{num} reactivate from cancelled suppressed: {repo_key} "
                 f"VCS issue closed")
        return False, ISSUE_CLOSED_SUPPRESS_REASON
    try:
        changed, _stage, _owner = _resume_issue_rows(
            repo_key, num, ("cancelled",),
            fallback_pending_review_stage=True)
        if changed and _stage in ("pending_review", "awaiting_input"):
            try:
                from src.api.session_store import set_issue_stage
                set_issue_stage(repo_key, f"#{num}", _resume_stage(_owner), _owner)
            except Exception as _se:
                log.warning(f"reactivate cancelled: sync task status failed "
                            f"{repo_key}/#{num}: {_se}")
        if changed:
            log.info(f"Issue #{num} reactivated from cancelled -> processing")
        return changed, ""
    except Exception as e:  # noqa: BLE001 - 与其它迁移入口一致不上抛
        log.warning(f"reactivate issue from cancelled failed {repo_key}/#{num}: {e}")
        return False, "error"


def reactivate_issue_from_failed(repo_key: str, issue_number: int,
                                 issue_id: int = 0, actor: str = "",
                                 reason: str = "") -> dict:
    """把 ``failed`` 需求重新激活为 ``processing``（Issue #7539，幂等）。

    与用户向 ``issue_resume_core`` 的区别：只改状态、不自动 A2A 续派——会话侧恢复后
    由调用方继续标准 awaiting-input / 流水线动作。真实变更同时清空 stage/owner_agent
    （与 reopen 同口径，防旧 stage=done 被展示为已完成）并写审计事件；重复调用返回
    ``changed:false`` + 可判别 reason，不重复写事件。
    """
    num = int(issue_number or 0)
    result = _transition_issue_status(
        repo_key, num, issue_id=issue_id,
        source_statuses=(FAILED_ISSUE_STATUS,),
        target_status="processing",
        idempotent_statuses=("processing", "active"),
        update_extra_sql=", stage='', owner_agent='', completed_reason=NULL, completed_at=NULL",
        log_label="Issue reactivate")
    result_reason = result.get("reason") or ""
    if not result.get("changed"):
        return {"changed": False, "status": result.get("status") or "",
                "current_status": result.get("current_status") or "",
                "reason": result_reason}
    status = result.get("status") or "processing"
    log.info(f"Issue reactivated from failed: {repo_key}/#{num} -> processing "
             f"issue={result.get('row')[0]} actor={actor or '-'}")
    _record_issue_status_transition(
        repo_key, num, FAILED_ISSUE_STATUS, "processing",
        action="reactivate", actor=actor, reason=reason)
    return {"changed": True, "status": status,
            "current_status": status,
            "prev_status": FAILED_ISSUE_STATUS, "reason": ""}


def reactivate_issue(repo_key: str, issue_number, operator_id=0,
                     operator: str = "") -> dict:
    """中转/失败/取消态回迁可处理态 ``processing``（幂等，复用既有单一迁移实现）。

    合法来源态取迁移矩阵 ``issue_transition_sources("processing")``：awaiting_input /
    pending_review 复用 ``_resume_issue_waiting``（含 pending_review 的 stage 回落），
    failed 复用 ``resume_issue_from_failed``，cancelled 复用 ``_reactivate_cancelled``
    （Issue #7655）；最终都落到 ``_resume_issue_rows`` 的条件更新，不另写一份迁移 SQL。
    completed 等不可回迁终态拒绝且不写状态；cancelled 的交付终态与 VCS 已关闭由
    ``_reactivate_cancelled`` 单点判定并直接回落对应 reason。

    返回 ``{"changed", "status", "reason"}``：
    ``""`` 真实迁移、``already_active``（active/processing 幂等）、``terminal_status``、
    ``terminal_delivery_suppressed``（交付终态 PR merged + Issue closed 抑制回迁）、
    ``issue_closed``（cancelled 且 VCS Issue 已关闭但非交付终态，按真实关闭抑制）、
    ``not_transitionable``、``issue_not_found``、``missing_repo_or_issue``、``error``。
    """
    num = native_issue_number(issue_number)
    if not repo_key or num in ("", None):
        return {"changed": False, "status": "", "reason": "missing_repo_or_issue"}
    cur = _read_issue_status(repo_key, num)
    if not cur:
        return {"changed": False, "status": "", "reason": "issue_not_found"}
    if cur in _ISSUE_TERMINAL_STATUSES and cur != "cancelled":
        return {"changed": False, "status": cur, "reason": "terminal_status"}
    if cur in _REACTIVATE_IDEMPOTENT_STATUSES:
        return {"changed": False, "status": cur, "reason": "already_active"}
    if cur not in _REACTIVATABLE_STATUSES:
        return {"changed": False, "status": cur, "reason": "not_transitionable"}
    _suppressed_reason = ""
    try:
        if cur == FAILED_ISSUE_STATUS:
            changed = resume_issue_from_failed(repo_key, num)
        elif cur == "cancelled":
            changed, _suppressed_reason = _reactivate_cancelled(repo_key, num)
        else:
            changed = _resume_issue_waiting(repo_key, num)
    except Exception as e:  # noqa: BLE001 - 与其它迁移入口一致不上抛
        log.warning(f"Issue reactivate failed {repo_key}/#{num}: {e}")
        return {"changed": False, "status": cur, "reason": "error"}
    status = _read_issue_status(repo_key, num) or cur
    if not changed and _suppressed_reason:
        return {"changed": False, "status": status, "reason": _suppressed_reason}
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
    if next_value is None:
        return True
    if not isinstance(next_value, str):
        return False
    return next_value.strip() in _LAST_NODE_NEXT_VALUES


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
    org_repo_key = str(dispatch.get("org_repo_key") or "")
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
    try:
        from src.api.session_store import get_issue_stage, get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config
        _issue_id = f"#{issue_number}"
        _st = get_issue_stage(repo_key, _issue_id) or {}
        _cur = (_st.get("stage") or "").strip()
        if not _cur or _cur in ("done", "pending_review"):
            return False
        _scene = get_issue_scene(repo_key, _issue_id)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _cfg = get_pipeline_config(_scene_id, repo_key=repo_key) or {}
        from src.domains.runtime.engine.engine_select import node_matches_agent_role
        for _n in (_cfg.get("nodes") or []):
            if node_matches_agent_role(_n, _cur):
                return _next_is_last_node(_n.get("next"))
        return False
    except Exception:
        return False

_ISSUE_TERMINAL_STATUSES = ("completed", "cancelled")

def issue_status_text(raw) -> str:
    return ((raw if raw is not None else "") or "").strip()


def _read_issue_status(repo_key: str, issue_number: int, c=None) -> str:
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
    _found, _stage, _status = read_issue_row_by_id(issue_id)
    return _status if _found else None



def read_issue_business_status_by_id(issue_id) -> tuple:
    return read_issue_row_by_id(issue_id)


def _has_other_active_nodes(cursor, repo_key: str, num, event_seq: int = 0) -> bool:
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

    非流水线事件（``admin_action``/``assignee_changed``）与留痕事件
    （``SYSTEM_TRACE_EVENT_TYPES``）都不是执行载体，不参与判据——它们落在失败与
    重试完成之间时，计入判据会让恢复永不发生或误判最新流水线态。

    节点维度：本次事件必须是该 Issue 的最新流水线事件，且同一 ``agent_type``
    的上一条流水线事件是 failed。另一个节点的完成不代表本节点已恢复；只有
    「失败后由本节点自己重试完成」才翻转。
    """
    from src.kernel.issue_ident import card_ident_number
    from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
    num = card_ident_number(issue_ref)
    if not num:
        return False
    _excluded = (*NON_PIPELINE_EVENT_TYPES, *SYSTEM_TRACE_EVENT_TYPES)
    _ex_ph = ",".join("?" for _ in _excluded)
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                "WHERE repo_key=? AND issue_number=? AND status='failed' "
                "AND ? = (SELECT MAX(seq) FROM events WHERE repo_key=? "
                "AND (issue_id=? OR issue_id=?) "
                f"AND event_type NOT IN ({_ex_ph})) "
                "AND 'failed' = (SELECT status FROM events WHERE repo_key=? "
                "AND (issue_id=? OR issue_id=?) AND agent_type=? "
                f"AND event_type NOT IN ({_ex_ph}) AND seq < ? "
                "ORDER BY seq DESC LIMIT 1)",
                (repo_key, num, int(event_seq or 0), repo_key, f"#{num}", str(num))
                + _excluded
                + (repo_key, f"#{num}", str(num), agent_type)
                + _excluded + (int(event_seq or 0),))
            changed = c.rowcount > 0
            _rt_db.commit()
        if changed:
            log.info(f"Issue #{num} resumed from failed on latest event seq={event_seq}")
        return changed
    except Exception as _e:
        log.warning(f"resume issue from failed on latest event failed "
                    f"{repo_key}/#{num} seq={event_seq}: {_e}")
        return False


_FAILED_RECONCILE_SOURCE_STATUSES = tuple(
    s for s in _PROGRESS_SOURCE_STATUSES if s in ("active", "processing"))
_FAILED_RECONCILE_SOURCE_SQL = ",".join(
    f"'{s}'" for s in _FAILED_RECONCILE_SOURCE_STATUSES)
_PIPELINE_SIGNAL_IGNORED_EVENT_TYPES = (
    "admin_action", "assignee_changed", *SYSTEM_TRACE_EVENT_TYPES)
_FAILED_RECONCILE_GRACE_SECONDS = int(
    (os.environ.get("GRAPE_FAILED_RECONCILE_GRACE_SECONDS") or "600").strip() or 600)


def _issue_ident_variants(issue_number) -> tuple:
    from src.kernel.issue_ident import normalize_issue_ident
    _s = str(issue_number if issue_number is not None else "").strip().lstrip("#")
    if not _s:
        return ()
    _s = normalize_issue_ident(_s)
    return tuple(dict.fromkeys([f"#{_s}", _s]))


# events.status 的在途派发词表：派发落 pending/queued，认领后 running/dispatched。
# 系统留痕不计入（不是执行载体，不能顶替原节点的失败/在途状态）。
_INFLIGHT_EVENT_STATUSES = ("pending", "queued", "dispatched", "running")
_FAILED_EVENT_STATUSES = ("failed", "timeout_failed")


def _issue_event_brief(row) -> dict:
    seq, status, agent_type, created_at, started_at, completed_at = row
    return {
        "seq": int(seq or 0),
        "status": str(status or ""),
        "agent_type": str(agent_type or ""),
        "created_at": normalize_event_time(created_at or ""),
        "started_at": normalize_event_time(started_at or ""),
        "completed_at": normalize_event_time(completed_at or ""),
    }


def issue_status_event_readout(repo_key: str, issue_number) -> dict:
    """Issue #7718：issues status get 的事件读数。

    返回 ``inflight_event``（最新在途派发）、``last_failed_event``（最近失败事件，
    含 seq 与时间戳）、``current_event``/``current_event_seq``（驱动主状态的事件）
    与 ``as_of``（读数时点）。与 a2a status / events detail 同读 events 权威状态；
    读失败返回空读数，调用方保持 issue 行既有状态。
    """
    from datetime import datetime, timezone

    out = {
        "inflight_event": None,
        "last_failed_event": None,
        "current_event": None,
        "current_event_seq": None,
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    ident_variants = _issue_ident_variants(issue_number)
    if not repo_key or not ident_variants:
        return out
    _cols = "seq, status, agent_type, created_at, started_at, completed_at"
    _where = (
        "repo_key=? AND issue_id IN ("
        + ",".join("?" * len(ident_variants))
        + ") AND event_type NOT IN ("
        + ",".join("?" * len(SYSTEM_TRACE_EVENT_TYPES))
        + ")")
    _base_params = [str(repo_key), *ident_variants, *SYSTEM_TRACE_EVENT_TYPES]

    def _latest(cursor, statuses=()):
        sql = f"SELECT {_cols} FROM events WHERE {_where}"
        params = list(_base_params)
        if statuses:
            sql += " AND status IN (" + ",".join("?" * len(statuses)) + ")"
            params.extend(statuses)
        cursor.execute(sql + " ORDER BY seq DESC LIMIT 1", params)
        return cursor.fetchone()

    try:
        with db_lock:
            c = _rt_db.cursor()
            _inflight_row = _latest(c, _INFLIGHT_EVENT_STATUSES)
            _failed_row = _latest(c, _FAILED_EVENT_STATUSES)
            _latest_row = _inflight_row or _latest(c)
        _inflight = _issue_event_brief(_inflight_row) if _inflight_row else None
        _current = _inflight or (_issue_event_brief(_latest_row) if _latest_row else None)
        out.update({
            "inflight_event": _inflight,
            "last_failed_event": _issue_event_brief(_failed_row) if _failed_row else None,
            "current_event": _current,
            "current_event_seq": (_current or {}).get("seq"),
        })
    except Exception as e:
        log.warning(f"issue status event readout failed {repo_key}/#{issue_number}: {e}")
    return out


@contextlib.contextmanager
def _reconcile_cursor(cursor=None):
    if cursor is not None:
        yield cursor
        return
    with db_lock:
        yield _rt_db.cursor()


def _batch_issues_with_active_tasks(repo_issue_keys, cursor=None) -> set:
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
    except Exception as e:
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
    except Exception as e:
        log.warning(f"failed-status reconcile: pipeline-event scan failed: {e}")
    return out


def _failed_signal_is_stale(completed_at: str, cutoff) -> bool:
    if not completed_at:
        return False
    try:
        _dt = datetime.fromisoformat(str(completed_at))
    except Exception:
        return False
    if _dt.tzinfo is None:
        from datetime import timezone as _tz
        _dt = _dt.replace(tzinfo=_tz.utc)
    return _dt <= cutoff


_FAILED_RECONCILE_BATCH_LIMIT = 200
_FAILED_RECONCILE_MAX_SCAN = 5000


def _issue_has_unconsumed_artifacts(repo_key: str, issue_number) -> bool:
    try:
        from src.api.watchdog_redispatch_guard import detect_unconsumed_artifacts
        return bool(detect_unconsumed_artifacts(repo_key, issue_number).get("hit"))
    except Exception as e:
        log.warning(f"failed-status reconcile: artifact guard skipped {repo_key}/#{issue_number}: {e}")
        return False


def _suspend_issue_for_unconsumed(repo_key: str, issue_number) -> None:
    try:
        from src.api.terminal_disposition import suspend_issue_for_unconsumed
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        suspend_issue_for_unconsumed(repo_key, issue_number,
                                     reason="unconsumed_artifacts")
        record_terminal_receipt(repo_key, f"#{issue_number}", "", 0,
                                kind="unconsumed_hold",
                                reason="unconsumed_artifacts")
    except Exception as e:
        log.warning(f"failed-status reconcile: suspend unconsumed failed "
                    f"{repo_key}/#{issue_number}: {e}")


def reconcile_failed_issue_statuses(limit: int = _FAILED_RECONCILE_BATCH_LIMIT,
                                    max_scan: int = _FAILED_RECONCILE_MAX_SCAN,
                                    cursor=None, repo_key: str = "") -> dict:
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
        except Exception as e:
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
        except Exception as e:
            log.warning(f"failed-status reconcile: update failed: {e}")
            break
        if len(rows) < _limit:
            break
    if _updated:
        log.info(f"failed-status reconcile: scanned={_scanned} updated={_updated}")
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("issue_status_failed_backfill",
                      detail={"repo_key": str(repo_key or ""),
                              "updated": int(_updated),
                              "scanned": int(_scanned),
                              "grace_seconds": int(_FAILED_RECONCILE_GRACE_SECONDS),
                              "source": "sweeper_reconcile_failed_issue_statuses"})
        except Exception as _au:
            log.warning(f"failed-status reconcile: audit log failed: {_au}")
    return {"scanned": _scanned, "updated": _updated}


def _review_checkpoint_invalidated(repo_key: str, issue_number: int) -> bool:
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
    try:
        from src.api.session_store import get_issue_stage, get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config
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
                log.warning(f"pipeline last-node check: next={_next} not in nodes "
                            f"(misconfig?) {repo_key}/#{issue_number} agent={agent_type}")
            return False
        return False
    except Exception as _e:
        log.warning(f"pipeline last-node check failed {repo_key}/#{issue_number}: {_e}")
        return False

def _find_github_mirror_repo_key(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.domains.mgmt import public as _mgmt_public_repo
        owner, repo = split_owner_repo(repo_key)
        if not owner or not repo:
            return ""
        gh_key = f"github:{owner}/{repo}"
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
    Issue #7539：``admin_action`` 审计事件（携带 actor 作为 agent_type）同样排除，
    避免冒充执行载体覆盖节点真实状态。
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
                    if _prev is None or _seq >= _prev[1]:
                        out[_ag] = (_st, _seq)
        return {k: v[0] for k, v in out.items()}
    except Exception as _e:
        log.warning(f"auto-finalize: latest event status query failed {repo_key}/{issue_id_tag}: {_e}")
        return out

def _event_scope_sql(num_s: str, alias: str = "") -> tuple:
    """``events`` 范围谓词的单一出处：``issue_id`` 双形态（带/不带 ``#``）+ 排除系统留痕。

    返回 ``(sql, params)``：``sql`` 以 ``AND`` 起头可直接拼进已有 ``WHERE``；``alias``
    传列前缀（``"e."`` / ``"e2."``），``params`` 按 ``?`` 的出现顺序排列。非流水线审计
    （``admin_action``/``assignee_changed``）与系统留痕（重派/停滞/阻塞）不是执行载体，
    混进来会顶替原节点的真实终态。
    """
    _excluded = tuple(_PIPELINE_SIGNAL_IGNORED_EVENT_TYPES)
    _ph = ",".join("?" for _ in _excluded)
    _sql = (f"AND {alias}issue_id IN (?, ?) "
            f"AND {alias}event_type NOT IN ({_ph}) ")
    return _sql, (f"#{num_s}", num_s, *_excluded)


def _claim_pending_review_stage(repo_key: str, issue_number, owner_agent: str) -> tuple:
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "UPDATE issue SET stage='pending_review', owner_agent=? "
                "WHERE repo_key=? AND issue_number=? AND COALESCE(stage,'')<>'pending_review'",
                (owner_agent, repo_key, issue_number))
            _rt_db.commit()
            _flipped = c.rowcount > 0
            log.info(f"[im-notify] pending_review stage claim "
                     f"{'flipped' if _flipped else 'already-pending'} "
                     f"{repo_key}/#{issue_number}")
            return _flipped, _flipped
    except Exception as _e:
        log.warning(f"[im-notify] pending_review stage claim failed, "
                    f"notify anyway {repo_key}/#{issue_number}: {_e}")
        return False, True


def _finalize_review_summary(repo_key: str, issue_number, agent_type: str) -> tuple:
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
    except Exception as _e:
        log.warning(f"[im-notify] finalize review summary read failed "
                    f"{repo_key}/#{issue_number}: {_e}")
        return _summary, _refs
    if not _row:
        return _summary, _refs
    try:
        _so = _json.loads(_row[0] or "{}") if _row[0] else {}
        if isinstance(_so, dict):
            _summary = str(_so.get("conclusion") or "").strip()
    except Exception as _e:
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
    except Exception as _e:
        log.warning(f"[im-notify] review summary parse failed (payload) "
                    f"{repo_key}/#{issue_number}: {_e}")
        _refs = ""
    return _summary, _refs


def finalize_issue_to_pending_review(repo_key: str, issue_id: str, agent_type: str,
                                     source: str = "pipeline") -> str:
    try:
        _num_s = (issue_id or "").strip().lstrip("#")
        if not _num_s or _num_s == "0" or _num_s.startswith("pr_"):
            return "noop:not_issue"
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
            return "noop:pending_review"

        if not _pipeline_last_node_check(repo_key, _num, agent_type):
            return "noop:not_last_node"

        from src.api.session_store import get_issue_scene
        from src.domains.mgmt.public import get_pipeline_config
        _scene = get_issue_scene(repo_key, _tag)
        _scene_id = (_scene[0] if _scene and _scene[0] else "") or "default"
        _nodes = (get_pipeline_config(_scene_id, repo_key=repo_key) or {}).get("nodes") or []
        _node_ids = [(_n.get("tag") or _n.get("id") or "").strip() for _n in _nodes]
        _node_ids = [n for n in _node_ids if n]
        _latest = _issue_latest_event_status_by_agent(repo_key, _tag)
        for _nid in _node_ids:
            _st = _latest.get(_nid)
            if _st in ("running", "dispatched", "pending"):
                return f"noop:node_running:{_nid}"
            if _st == "failed":
                from src.domains.runtime.issues_center import set_issue_stage_with_pending_review_notify
                set_issue_stage_with_pending_review_notify(
                    repo_key, _tag, "pending_review", agent_type,
                    review_points=f"流水线节点 {_nid} 执行失败，任务已回退至待审核（人工确认路径），"
                                  f"请确认后续处理方式")
                log.info(f"Issue #656: node {_nid} failed → pending_review "
                         f"(manual confirm path) {repo_key}/{_tag}")
                if _nid == "qa":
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

        try:
            from src.domains.runtime.qa_gate import gate_or_annotate
            _qa_info = gate_or_annotate(repo_key, _num)
            if _qa_info.get("blocked"):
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
                if _first_pending:
                    try:
                        _schedule_pending_review_notify(
                            repo_key, _num,
                            "QA 门禁未通过，交付结果待人工判断（需求已转入待人工确认）", "")
                        log.info(f"[im-notify] qa blocked → pending_review notify scheduled "
                                 f"{repo_key}/{_tag} (seq={_qa_info.get('event_seq')})")
                    except Exception as _ne:
                        log.warning(f"[im-notify] qa blocked notify failed "
                                    f"{repo_key}/{_tag}: {_ne}")
                _stage_ok = _stage_ok or _claim_landed
                log.info(f"Issue #1739: qa failed → pending_review "
                         f"{repo_key}/{_tag} (seq={_qa_info.get('event_seq')}, stage_ok={_stage_ok})")
                return "qa_failed_blocked" if _stage_ok else "qa_failed_blocked_stage_error"
        except Exception as _qe:
            log.warning(f"Issue #1739: qa gate check failed (fail-open) "
                        f"{repo_key}/{_tag}: {_qe}")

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
            log.warning(f"finalize stage=pending_review failed {repo_key}/{_tag}: {_se}, retry once")
            try:
                set_issue_stage(repo_key, _tag, "pending_review", source or "pipeline")
            except Exception as _se2:
                log.warning(f"finalize stage=pending_review retry failed {repo_key}/{_tag}: {_se2} "
                            f"(will be compensated on next event)")
        try:
            _rp, _refs = _finalize_review_summary(repo_key, _num, agent_type)
            _schedule_pending_review_notify(repo_key, _num, _rp or "本次结论未能读取", _refs)
            log.info(f"[im-notify] finalize→pending_review notify scheduled "
                     f"{repo_key}/{_tag} (agent={agent_type})")
        except Exception as _ne:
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


def _review_pass_resume_stage(c, repo_key: str, issue_number: int) -> str | None:
    c.execute(
        "SELECT stage, owner_agent FROM issue "
        "WHERE repo_key=? AND issue_number=?",
        (repo_key, issue_number))
    _row = c.fetchone()
    _cur_stage = ((_row[0] or "") if _row else "").strip()
    _owner = ((_row[1] or "") if _row else "").strip()
    if _cur_stage in _RESUME_STAGE_SENTINELS:
        return _resume_stage(_owner)
    return None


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
            _questions = (f"审核未通过，Agent 需要你补充信息后继续：{(reason or '').strip()}").rstrip("：")
            if _t == "awaiting_input":
                from src.domains.runtime.awaiting_input import record_declaration
                record_declaration(repo_key, issue_number, _questions)
            maybe_notify_review_point_status(repo_key, issue_number, _t, _questions)
            return f"rejected_{_t}"
        return _review_noop_reason(repo_key, issue_number, _t)
    except Exception as _e:
        log.warning(f"review_reject failed {repo_key}/#{issue_number}: {_e}")
        return "noop:error"

def _get_issue_subtask_mode(repo_key: str, issue_number: int) -> int:
    from src.api.session_store import get_issue_stage
    issue_id = f"#{issue_number}"
    state = get_issue_stage(repo_key, issue_id) or {}
    if state.get("is_subtask_mode"):
        return 1
    parent = state.get("parent_issue_id", "") or ""
    if parent and str(parent).replace("#", "").strip():
        return 1
    return 0

def _get_issue_parent_id(repo_key: str, issue_number: int) -> str:
    from src.api.session_store import get_issue_stage
    issue_id = f"#{issue_number}"
    state = get_issue_stage(repo_key, issue_id) or {}
    return (state.get("parent_issue_id") or "").strip()

def _get_issue_parent(repo_key: str, issue_number: int):
    parent = _get_issue_parent_id(repo_key, issue_number)
    parent_num = str(parent).replace("#", "").strip()
    if not parent_num:
        return 0
    if parent_num.isdigit():
        return int(parent_num)
    return parent_num

def _get_issue_title(repo_key: str, issue_number: int) -> str:
    _EVENT_TYPE_NAMES = {
        "issue_opened", "issue_updated", "issue_comment", "issue_labeled",
        "issue_closed", "push", "tag_created", "release_created",
        "pull_request_opened", "pull_request_updated", "pull_request_merged",
        "note_hook_pr", "vod_signal", "a2a_event", "build_start", "build_failure",
        "deploy_start", "deploy_failure", "deploy_finish",
    }
    def _is_placeholder(t):
        return not t or t in _EVENT_TYPE_NAMES or t.startswith("A2A:") or t.startswith("A2A (订阅):")
    from src.domains.runtime.vcs.event_types import ALL_ISSUE_EVENTS
    with runtime_read(_rt_db) as c:
        try:
            row = _issue_repo.select_latest_event_title(
                c, repo_key, f"#{issue_number}", tuple(ALL_ISSUE_EVENTS))
            if row:
                t = row[0] or ""
                if not _is_placeholder(t):
                    return t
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
    from src.kernel.repo_key import split_owner_repo, issue_web_url
    if not issue_number:
        return ""
    owner, repo = split_owner_repo(repo_key)
    if not owner or not repo:
        return ""
    return issue_web_url(str(repo_key), issue_number)

def _build_notify_actions(repo_key: str, issue_number: int, conv_id: str) -> list:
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
    "pr_pending_merge": "green",
}

_IM_NOTIFY_TITLES = {
    "task": "📋 信息知会",
    "awaiting": "❓ 需求待澄清",
    "pending_review": "🔎 需求待审核",
    "pr_pending_merge": "📮 有 PR 待合入",
}

def _build_notify_fields(repo_key: str, issue_number: int) -> list:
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
    return f"发送时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}"

_IM_NOTIFY_COUNTERS: dict[str, int] = {}

def _im_notify_counter(key: str) -> None:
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
            if not (_res.get("failed") or _res.get("skipped")):
                _im_notify_counter("skipped_no_ctx")
            log.warning(f"[im-notify] {kind}: no channel delivered "
                        f"(sent={_res.get('sent')} failed={_res.get('failed')} "
                        f"skipped={_res.get('skipped')})")
    except Exception as e:
        log.warning(f"[im-notify] {kind} _run_notify_event error: {e}")


async def _run_notify(ctx, api, user_id: str, conv_id: str, open_id: str,
                      task_description: str, repo_key: str, issue_number: int, cfg: dict):
    notify_text = (f"你有一条新任务待处理。\n\n{task_description}"
                   if (task_description or "").strip() else "你有一条新任务待处理。")
    await _run_notify_event(
        ctx, api, user_id, conv_id, open_id, "task", notify_text, repo_key, issue_number,
        conv_note_text="请到任务中心『去对话』查看并处理。你的第一条回复将创建会话。")


async def _run_awaiting_notify(ctx, api, user_id: str, conv_id: str, open_id: str,
                               questions: str, repo_key: str, issue_number: int, cfg: dict,
                               issue_title: str = ""):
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
    _refs_suffix = (f"\n\n参考: {references}" if (references or "").strip() else "")
    _pr_titles = await asyncio.to_thread(_resolve_pr_titles, repo_key,
                                         references, review_points)
    notify_text = (f"请审核确认以下交付审核点：\n\n{review_points}{_refs_suffix}"
                   if (review_points or "").strip() else "请审核确认交付结果。")
    await _run_notify_event(
        ctx, api, user_id, conv_id, open_id, "pending_review", notify_text,
        repo_key, issue_number, issue_title=issue_title, pr_titles=_pr_titles,
        conv_note_text=f"{review_points}{_refs_suffix}")


_NOTIFY_TASKS: set = set()


async def _notify_without_foreground_budget(coro):
    with foreground_lock_budget(0):
        return await coro


def _reap_notify_task(task) -> None:
    _NOTIFY_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception as e:
        log.warning(f"[im-notify] background notify state unreadable: {e}")
        return
    if exc is not None:
        log.warning(f"[im-notify] background notify failed: {exc}")


def _fire_notify_coro(coro) -> None:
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
    loop = None
    try:
        from src.domains.runtime.im import engine_wiring as _ew
        for _api in (getattr(_ew, "_feishu_api_cache", {}) or {}).values():
            _sess = getattr(_api, "_session", None)
            _lp = getattr(_sess, "_loop", None) if _sess else None
            if _lp is not None and _lp.is_running():
                loop = _lp
                break
        if loop is None:
            import sys as _sys
            _api_main = _sys.modules.get("src.api.main")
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
    try:
        asyncio.run(coro)
    except Exception as _re:
        log.warning(f"[im-notify] sync-loop fallback notify failed (payload may bind "
                    f"a shared aiohttp session to the main loop): {_re}")


def _issue_status_by_tag(repo_key: str, issue_id: str) -> str:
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
    try:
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


def maybe_notify_review_point_status(repo_key: str, issue_number, new_status: str,
                                     text: str = "") -> None:
    try:
        from src.domains.runtime.awaiting_input import native_issue_key
        _num = native_issue_key(issue_number)
        if not _num or new_status not in ("pending_review", "awaiting_input"):
            return
        from src.domains.runtime.im.notify import (
            NOTIFY_KIND_AWAITING, NotifyOutcomeState,
            enqueue_user_notify, enqueue_user_notify_outcome)
        # dedupe=False → INSERT OR REPLACE：状态通知的幂等守卫在调用方
        # （cur != ns 真实变更才进来），outbox 同单号历史终态行（expired/failed）
        # 不应吞掉新一次的真实状态变更（否则 pending_review↔processing 往返后
        # 第二次置位永远无卡）。事件桶单号机制覆盖 handoff_alert 的跨周期场景，
        # 普通状态通知走 replace 直发。
        _targets = _resolve_issue_notify_targets(repo_key, _num)
        _uid = _targets.get("user_id") or 0
        _conv_id = str(_targets.get("conv_id") or "")
        if new_status == "pending_review":
            _text = (f"审核点：{text or '请审核确认交付结果'}")
            enqueue_user_notify(_uid, "pending_review",
                                _text, repo_key=repo_key, issue_number=_num,
                                conv_id=_conv_id, dedupe=False)
        else:
            _text = (f"Agent 需要你补充以下信息：\n\n{text or 'Agent 需要你补充信息。'}")
            _out = enqueue_user_notify_outcome(
                _uid, NOTIFY_KIND_AWAITING, _text, repo_key=repo_key, issue_number=_num,
                conv_id=_conv_id, dedupe=False)
            if _out.state is not NotifyOutcomeState.QUEUED:
                # 降级事实挂到 Issue 时间线（runtime_blocked），等待卡据此显示「通知未送达」；
                # 成功入队不记录。
                from src.domains.insight.observability.notify_degraded import (
                    NOTIFY_DEGRADED_KIND_AWAITING_INPUT, REASON_SEND_FAILED,
                    record_notify_degraded)
                record_notify_degraded(
                    repo_key=repo_key, issue_number=_num, user_id=_uid,
                    reason=_out.reason or REASON_SEND_FAILED,
                    kind=NOTIFY_DEGRADED_KIND_AWAITING_INPUT)
    except Exception as e:
        log.warning(f"[im-notify] review-point dispatch {repo_key}#{issue_number}->{new_status} failed: {e}")


def _resolve_notify_uid(repo_key: str, issue_number: int):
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




_PR_PENDING_MERGE_NOTIFIED: set = set()
_PR_PENDING_MERGE_SET_CAP = 10000
_PR_SCAN_PAGE_SIZE = 50
_PR_SCAN_MAX_PAGES = 4
_PR_NOTIFY_MAX_PER_ISSUE = 3


def _pr_pending_merge_dedup_mark(repo_key: str, pr_number: int,
                                 issue_number: int = 0) -> bool:
    key = (repo_key, int(pr_number), int(issue_number or 0))
    if key in _PR_PENDING_MERGE_NOTIFIED:
        return True
    if len(_PR_PENDING_MERGE_NOTIFIED) >= _PR_PENDING_MERGE_SET_CAP:
        _PR_PENDING_MERGE_NOTIFIED.clear()
        log.info("[im-notify] pr pending-merge dedup set capped, cleared")
    _PR_PENDING_MERGE_NOTIFIED.add(key)
    return False


def _pr_vcs_client(repo_key: str):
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


def post_issue_comment_public(repo_key: str, issue_number, body: str) -> bool:
    """跨模块入口：用仓库 bot 身份在 Issue 下回帖；无凭据返回 False。"""
    from src.kernel.issue_ident import native_issue_number
    client = _pr_vcs_client(repo_key)
    if client is None or not hasattr(client, "post_issue_comment"):
        return False
    num = native_issue_number(issue_number) or issue_number
    resp = client.post_issue_comment(int(num), body)
    return isinstance(resp, dict) and "error" not in resp


def close_issue_vcs_public(repo_key: str, issue_number) -> bool:
    """跨模块入口：在 VCS 侧关闭 Issue；无凭据返回 False。"""
    from src.kernel.issue_ident import native_issue_number
    client = _pr_vcs_client(repo_key)
    if client is None or not hasattr(client, "close_issue"):
        return False
    resp = client.close_issue(int(native_issue_number(issue_number) or issue_number))
    return isinstance(resp, dict) and "error" not in resp


def confirm_process_issue_done_public(repo_key: str, issue_number, reason: str) -> int:
    """跨模块入口：过程单终态收尾，允许从可恢复暂停态一并收敛。"""
    return confirm_issue_done(
        repo_key, issue_number, confirmed_by=reason, completed_reason=reason,
        stage_agent="issue", extra_statuses=CONFIRMABLE_ISSUE_STATUSES,
        skip_stage_if_no_change=True)


def _pr_ref_of(side) -> str:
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


_PR_TITLE_LOOKUP_MAX = _NOTIFY_PR_TITLE_FIELDS_MAX
_PR_TITLE_LINE_MAX = 120


def _pr_nums_from_notify_text(*texts) -> list:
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
            except Exception as e:
                log.warning(f"[im-notify] pr title lookup #{n} error: {e}")
                continue
            if not isinstance(detail, dict) or detail.get("error"):
                continue
            _t = str(detail.get("title") or "").strip()
            out.append((f"#{n} {_t}".strip())[:_PR_TITLE_LINE_MAX])
        return out
    except Exception as e:
        log.warning(f"[im-notify] resolve pr titles repo={repo_key} failed: {e}")
        return []


def _pr_related_issue_nums(pr: dict) -> set:
    """PR ↔ Issue 关联信号（结构化关联、标题/正文显式关联与 ``/issues/N``）。

    由 `issue_ref_filter.extract_pr_issue_nums` 单点解析：`issues` 数组、
    `inner_issue_nums` 编码串、源分支 `issue-N` 三者取并集，再叠加标题/正文中的
    声明式关联与 `/issues/N` 链接（同号显式关联保留）；仅标题中的裸 `#N` 自引用
    按弱信号排除。

    正文与评论里的裸 `#N` 是背景引用，会混入被巡检关闭的旧 PR 号与同号 PR/Issue；
    以它推断关联会把对账事件派发到无关 Issue（Issue #6615），故裸 `#N` 不参与判定。
    待合入扫描的 `list_prs`/`get_pr` 详情不拉取 PR 评论，评论显式关联不在该扫描口径内；
    `delivery_verify` 与 405 回退由调用方显式传入评论后复用同一解析。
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
    await asyncio.to_thread(maybe_notify_prs_pending_merge, repo_key, issue_number,
                            qa_summary, pr_number_hint)


def maybe_notify_prs_pending_merge(repo_key: str, issue_number: int,
                                   qa_summary: str = "", pr_number_hint: int = 0) -> int:
    """Issue #1211 挂钩点：QA 通过/自动结单后检测关联 open PR → 调度「📮 有 PR 待合入」通知。

    - pr_number_hint>0（review-pass 端点显式透传）→ 直接取 PR 详情，state open 才通知；
      =0 → 扫描仓库 open PR 列表按关联匹配（结构化 `issues`/`inner_issue_nums`/源分支
      `issue-N`、标题/正文声明式与 `/issues/N`、标题裸 `#N` 除自身号外；该扫描不拉取
      PR 评论，评论显式关联不参与）。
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
    out = {"user_id": 0, "assignee": "", "title": "", "conv_id": "", "open_id": "",
           "ctx": None, "api": None, "cfg": {}}
    try:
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
        _uid_ok = str(out["user_id"] or "").strip() not in ("", "0")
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
            import sys as _sys
            api_main = _sys.modules.get("src.api.main")
            bm = getattr(api_main, "bot_manager", None) if api_main is not None else None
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

_STAGE_CREATED_OWNER = "pending_trigger"

def persist_issue_no_dispatch(repo_key: str, issue_number, assignee: str = "",
                              title: str = "", description: str = "",
                              creator: str = "") -> None:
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
    except Exception as _e:
        log.warning(f"persist no_dispatch failed for {repo_key}#{_num}: {_e}")


def is_issue_dispatch_suppressed(repo_key: str, issue_id) -> bool:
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
    scene_name: str = ""
    is_subtask_mode: int = 0
    org_context_snapshot_id: str = ""
    skip_terminal_sre: bool = False
    precheck_skip_terminal_sre: bool = False

    trigger_pipeline: bool = True

class TaskStatusBody(BaseModel):
    status: str = ""

_TASK_STATUS_FLOWS = {
    "active": ("processing", "awaiting_input", "pending_review", "cancelled", FAILED_ISSUE_STATUS),
    "processing": ("awaiting_input", "pending_review", "completed", "cancelled", "active", FAILED_ISSUE_STATUS),
    "awaiting_input": ("processing", "pending_review", "cancelled"),
    "pending_review": ("processing", "completed", "cancelled", "awaiting_input"),
    "completed": ("pending_review",),
    "cancelled": ("active",),
    # Issue #4238：failed 为可恢复终态，允许回到 processing（重派/恢复）、cancelled（人工取消）
    # 或 pending_review（迟到审核点结算）；禁止直接 completed（confirm-done/admin-confirm-done
    # 另有 400 拦截）。Issue #7539：失败待澄清属合理业务状态，放开 failed → awaiting_input。
    FAILED_ISSUE_STATUS: ("processing", "cancelled", "pending_review", "awaiting_input"),
}


def issue_transition_sources(target_status: str) -> tuple:
    _t = str(target_status or "").strip()
    return tuple(s for s, targets in _TASK_STATUS_FLOWS.items() if _t in targets)
_REACTIVATABLE_STATUSES = issue_transition_sources("processing")
_REACTIVATE_IDEMPOTENT_STATUSES = ("active", "processing")


class TaskConfirmBody(BaseModel):
    confirmation: str = "user_confirmed"

def get_issue_skip_terminal_sre(repo_key: str, issue_number) -> bool:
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
    try:
        from src.kernel.repo_key import split_owner_repo
        _owner, _rname = split_owner_repo(repo_key)
        _attach_cleanup_dir(_owner, _rname, str(issue_number))
    except Exception as _e:
        log.warning(f"Attachment cleanup failed: {_e}")

def confirm_issue_done(repo_key: str, issue_number: "int | str", confirmed_by: str = "issue_comment",
                       extra_statuses: tuple = (), skip_stage_if_no_change: bool = True,
                       completed_reason: "str | None" = None, stage_agent: str = "user"):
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
    _cleanup_auto_transferred_attachments(repo_key, issue_number)
    return affected

def mark_issue_manual_status(repo_key: str, issue_number: "int | str",
                              reason: str = "needs_human_terminal") -> str:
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
        changed = bool(getattr(c, "rowcount", 0) or 0)
        _rt_db.commit()
        c.execute("SELECT status, stage, owner_agent FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (repo_key, num))
        row = c.fetchone()
    status = (row[0] or "") if row else ""
    if changed:
        from src.domains.runtime.awaiting_input import record_declaration
        record_declaration(repo_key, num, reason)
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
    from src.api.pipeline_constants import RESUMABLE_ISSUE_STATUSES
    from src.domains.runtime.vcs.api_client import _native_issue_number
    num = _native_issue_number(str(issue_number).lstrip("#"))
    try:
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
        from src.api.session_store import set_issue_stage
        set_issue_stage(repo_key, f"#{num}", stage, owner_agent)
    except Exception as e:
        log.warning(f"resume_issue_from_manual: sync task status failed: {e}")
    log.info(f"Issue #{issue_number} resumed from manual → processing/{stage}")
    return True


def get_issue_lifecycle_status(repo_key: str, issue_number: "int | str") -> str:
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
    with db_lock:
        c = _rt_db.cursor()
        affected = cancel_issue_rows(c, repo_key, issue_number)
        _rt_db.commit()
    log.info(f"Issue #{issue_number} cancelled ({affected} tasks)")
    _cleanup_auto_transferred_attachments(repo_key, issue_number)
    return affected

def resume_issue_task(repo_key: str, issue_number: int):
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

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

_PRODUCTION_RELEASE_APPROVAL_TTL = int(
    os.environ.get("PRODUCTION_RELEASE_APPROVAL_TTL") or 24 * 3600)

_FULL_SHA_RE = None

def _is_full_sha(candidate_sha: str) -> bool:
    global _FULL_SHA_RE
    if _FULL_SHA_RE is None:
        import re
        _FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
    return bool(_FULL_SHA_RE.match(candidate_sha or ""))

def _latest_sre_acceptance(repo_key: str, issue_number: int) -> dict | None:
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
    except Exception as _e:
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
    try:
        _num = str(issue_number or "").lstrip("#").strip()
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
    _sha_short = (candidate_sha or "")[:12]
    _env = (target_env or "").strip()
    _title = f"发布子单：需求 #{issue_number} → {_env} @ {_sha_short}"
    return _title[:200]

def _release_subissue_body(repo_key: str, issue_number: int, candidate_sha: str,
                           target_env: str, evidence_ref: str,
                           approved_by: "str | int", approved_at: str) -> str:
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
    from src.kernel.repo_key import to_repo_key, split_owner_repo, parse_repo_key
    repo_key = to_repo_key(repo_key)
    candidate_sha = (candidate_sha or "").strip().lower()
    target_env = (target_env or "").strip()
    evidence_ref = (evidence_ref or "").strip()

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

    _sre_ev = _latest_sre_acceptance(repo_key, issue_number)
    if not _sre_ev:
        raise ProductionReleaseError(
            "no_sre_acceptance",
            "该需求无已完成的 SRE 验收事件：缺少验收证据，拒绝创建发布子单")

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

    if not target_env or len(target_env) > 64:
        raise ProductionReleaseError(
            "invalid_target", "target_env 必填且不超过 64 字符（指定生产环境标识）")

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

    _owner, _rname = split_owner_repo(repo_key)
    _provider, _, _ = parse_repo_key(repo_key)
    _title = _release_subissue_title(issue_number, target_env, candidate_sha)
    _body_txt = _release_subissue_body(repo_key, issue_number, candidate_sha,
                                       target_env, evidence_ref, approved_by, _approved_at)
    _sub_num = 0
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _client = VcsApiClient(_provider, api_token or "", _owner, _rname)
        _resp = _client.create_issue(_title, _body_txt, assignee="")
        if isinstance(_resp, dict):
            _sub_num = _native_issue_number(_resp.get("number") or _resp.get("iid") or 0)
    except Exception as _e:
        raise ProductionReleaseError(
            "release_create_failed",
            f"创建发布子单 Issue 失败：{str(_e)[:200]}", status=502)
    if not _sub_num:
        raise ProductionReleaseError(
            "release_create_failed",
            "创建发布子单 Issue 失败（平台响应无 issue number）", status=502)
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        record_outbound(_provider, repo_key, "issue", str(_sub_num),
                        issue_number=str(_sub_num),
                        content_hash=content_hash_md5(_body_txt))
    except Exception as _le:
        log.warning(f"outbound_ledger record (release subissue) failed: {_le}")

    try:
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
    try:
        _sync_release_fields(repo_key, _sub_num, _native_issue_number(issue_number), candidate_sha, target_env,
                             evidence_ref, approved_by, _approved_at)
    except Exception as _e:
        from src.kernel.db_errors import duplicate_key
        if duplicate_key(_e):
            raise ProductionReleaseError(
                "duplicate",
                f"该绑定已存在发布子单（并发提交命中唯一约束，sub_issue_number={_sub_num}）",
                status=409)
        raise ProductionReleaseError(
            "release_archive_failed",
            f"发布子单绑定要素落库失败（sub_issue_number={_sub_num}，平台 Issue 已创建，"
            f"请人工核对）：{str(_e)[:200]}", status=500)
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
    import json as _json
    from src.kernel.repo_key import account_from_repo_key, from_repo_key
    from src.domains.runtime.routes.webhook import a2a_endpoint, A2AHandoffBody
    _repository = from_repo_key(repo_key) or repo_key.split(":", 1)[-1]
    _account = account_from_repo_key(repo_key) if "/" in _repository else ""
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
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT release_target_env, release_result FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, _native_issue_number(issue_number)))
            row = c.fetchone()
        if not row or not (row[0] or ""):
            return False
        if row[1]:
            return True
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

DEDUP_UPSTREAM_TIMEOUT = 8
DEDUP_FALLBACK_MAX_PAGES = 3
DEDUP_FALLBACK_PAGE_SIZE = 50
CREATE_HTTP_TIMEOUT = 15
CREATE_UPSTREAM_TIMEOUT = 25
CREATE_RECONCILE_TIMEOUT = 5
RECONCILE_ABANDON_GRACE = 5


def _dedup_repo_key(owner: str, repo: str, provider: str = "gitcode") -> str:
    from src.kernel.repo_key import to_repo_key
    return to_repo_key(f"{owner}/{repo}", provider or "gitcode")


_DEDUP_TERMINAL_ISSUE_SQL = ",".join(f"'{s}'" for s in DEDUP_TERMINAL_ISSUE_STATUSES)

_OPEN_ISSUE_LEDGER_SQL = (
    "SELECT issue_number, status FROM issue "
    "WHERE repo_key=? AND {title_match} AND vcs_exists=1 "
    f"  AND COALESCE(status,'') NOT IN ({_DEDUP_TERMINAL_ISSUE_SQL}) "
    "ORDER BY id DESC LIMIT 1"
)


def _dedup_latest_task_status(cursor, repo_key: str, issue_number) -> str:
    variants = _issue_ident_variants(issue_number)
    if not variants:
        return ""
    ph = ",".join("?" for _ in variants)
    try:
        row = cursor.execute(
            f"SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id IN ({ph}) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, *variants)).fetchone()
    except Exception as e:
        log.warning(f"dedup latest task status query failed repo={repo_key} "
                    f"issue={issue_number}: {e}")
        return ""
    return str(row[0] or "").strip() if row else ""


def _dedup_issue_row_is_terminal(cursor, repo_key: str, issue_number,
                                 issue_status=None) -> bool:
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
    try:
        with db_lock:
            return _dedup_issue_row_is_terminal(_rt_db.cursor(), repo_key, issue_number)
    except Exception as e:
        log.warning(f"dedup VCS hit terminal check failed repo={repo_key} "
                    f"issue={issue_number}: {e}")
        return False


def _find_open_issue_by_title_ledger(owner: str, repo: str, title: str,
                                     provider: str = "gitcode") -> tuple[bool, int | None]:
    repo_key = _dedup_repo_key(owner, repo, provider)
    norm_title = (title or "").strip()
    if not repo_key or not norm_title:
        return False, None
    try:
        with db_lock:
            c = _rt_db.cursor()
            row = c.execute(
                _OPEN_ISSUE_LEDGER_SQL.format(title_match="title=?"),
                (repo_key, norm_title)).fetchone()
            if not row:
                row = c.execute(
                    _OPEN_ISSUE_LEDGER_SQL.format(title_match="TRIM(title)=?"),
                    (repo_key, norm_title)).fetchone()
            if row and row[0]:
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
    from src.domains.runtime.vcs.api_client import create_client
    _rk = f"{provider}:{owner}/{repo}"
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
    if use_ledger:
        authoritative, num = _find_open_issue_by_title_ledger(owner, repo, title, provider=provider)
        if num is not None:
            return num
        if authoritative:
            return None
    return _find_open_issue_by_title_vcs(api_token, owner, repo, title,
                                          provider=provider, max_pages=max_pages,
                                          timeout=timeout)



DEDUP_RATE_LIMIT_RETRY_AFTER = 30


def _dedup_upstream_status(exc: Exception) -> int:
    from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
    _code = extract_http_status_from_exc(exc)
    if _code:
        return int(_code)
    import re as _re
    _m = _re.search(r"HTTP (\d{3})", str(exc))
    return int(_m.group(1)) if _m else 0


def _dedup_is_degradable(upstream_code: int) -> bool:
    return upstream_code == 0 or 500 <= upstream_code < 600


def _dedup_skip_reason_for(upstream_code: int) -> str:
    return "upstream_5xx" if 500 <= int(upstream_code or 0) < 600 else "upstream_unavailable"


def _dedup_hard_error_for(upstream_code: int, *, using_user_token: bool,
                          trace_id: str, idempotency_key: str,
                          provider: str = "") -> HTTPException:
    from src.domains.runtime.vcs.token_error import (BOT_TOKEN_INVALID_MSG,
                                                     GITCODE_USER_TOKEN_INVALID_MSG)
    if upstream_code == 401:
        if using_user_token:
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
    return HTTPException(status_code=502, detail={
        "code": 502,
        "message": f"查重失败：上游返回异常（HTTP {upstream_code}），请稍后重试",
        "trace_id": trace_id,
        "idempotency_key": idempotency_key})


def _dedup_retry_backoff_sec() -> float:
    try:
        _v = float(os.environ.get("DEDUP_RETRY_BACKOFF_SEC", "1.0"))
    except (TypeError, ValueError):
        return 1.0
    return _v if _v > 0 else 0.0


def _dedup_recheck_delay_sec() -> float:
    try:
        _v = float(os.environ.get("DEDUP_RECHECK_DELAY_SEC", "30"))
    except (TypeError, ValueError):
        return 30.0
    return _v if _v >= 0 else 30.0


def _observe_dedup_fail(upstream_code: int) -> str:
    try:
        from src.kernel.issue_create_metrics import observe_dedup_failed
        return observe_dedup_failed(upstream_code)
    except Exception:
        return ""


def _close_duplicate_issue_and_linkback(api_token: str, provider: str, owner: str,
                                         repo: str, dup_num, orig_num,
                                         title: str, trace_id: str = "") -> dict:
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
    _delay = _dedup_recheck_delay_sec() if delay is None else float(delay)
    if _delay > 0:
        await asyncio.sleep(_delay)
    return await asyncio.to_thread(
        _post_create_dedup_recheck_once, api_token, provider, owner, rname,
        title, created_num, trace_id)


_dedup_recheck_tasks: set = set()


def _schedule_post_create_dedup_recheck(api_token: str, provider: str, owner: str,
                                        rname: str, title: str, created_num,
                                        trace_id: str = "") -> None:
    try:
        _t = asyncio.ensure_future(_post_create_dedup_recheck(
            api_token, provider, owner, rname, title, created_num, trace_id=trace_id))
        _dedup_recheck_tasks.add(_t)
        _t.add_done_callback(_dedup_recheck_tasks.discard)
    except Exception as _e:
        log.warning(f"create_task: schedule dedup recheck failed (repo={owner}/{rname}): {_e}")


def _post_create_dedup_recheck_sync(api_token: str, provider: str, owner: str,
                                    rname: str, title: str, created_num,
                                    trace_id: str = "", delay: float | None = None) -> dict:
    import time as _time
    _delay = _dedup_recheck_delay_sec() if delay is None else float(delay)
    if _delay > 0:
        _time.sleep(_delay)
    return _post_create_dedup_recheck_once(api_token, provider, owner, rname,
                                           title, created_num, trace_id)


def _schedule_post_create_dedup_recheck_thread(api_token: str, provider: str, owner: str,
                                               rname: str, title: str, created_num,
                                               trace_id: str = "") -> None:
    try:
        import threading as _threading
        _t = _threading.Thread(
            target=_post_create_dedup_recheck_sync,
            args=(api_token, provider, owner, rname, title, created_num),
            kwargs={"trace_id": trace_id},
            daemon=True,
            name=f"dedup-recheck-{owner}-{rname}-{created_num}")
        _t.start()
    except Exception as _e:
        log.warning(f"create_standard_task: schedule dedup recheck failed "
                    f"(repo={owner}/{rname}): {_e}")


_ISSUE_EXTERNAL_SYNC_TABLE = "grape_t_issue_external_sync"
_ISSUE_EXTERNAL_SYNC_TASKS: set = set()
_issue_external_sync_table_ready = False


def _external_sync_enabled() -> bool:
    return str(os.environ.get("ISSUE_EXTERNAL_SYNC", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _external_sync_autorun() -> bool:
    if os.environ.get("ISSUE_EXTERNAL_SYNC_AUTORUN") is not None:
        return str(os.environ.get("ISSUE_EXTERNAL_SYNC_AUTORUN")).strip().lower() not in (
            "0", "false", "off", "no")
    return not os.environ.get("PYTEST_CURRENT_TEST")


def _ensure_external_sync_table() -> None:
    global _issue_external_sync_table_ready
    if _issue_external_sync_table_ready:
        return
    from src.domains.runtime.migrations.issue_external_sync import (
        ensure_issue_external_sync_table,
    )
    ensure_issue_external_sync_table()
    _issue_external_sync_table_ready = True


def _external_sync_backoff_sec(attempts: int) -> float:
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
        except Exception:
            pass
        try:
            c.execute(
                f"SELECT MAX(preassigned_number) FROM {_ISSUE_EXTERNAL_SYNC_TABLE} "
                "WHERE repo_key=?", (repo_key,))
            _r = c.fetchone()
            if _r and _r[0]:
                _max = max(_max, int(_r[0]))
        except Exception:
            pass
    return _max + 1


def _insert_external_sync_row(*, repo_key: str, owner: str, repo: str, provider: str,
                              preassigned_number: int, title: str, body_text: str,
                              assignee: str, creator: str, scene_id: str,
                              scene_name: str, trigger_pipeline: bool = True) -> str:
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
    try:
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        _cred = resolve_credential_detailed(repo_key, probe=False)
        if _cred and _cred.ok and _cred.token:
            return _cred.token
    except Exception as _e:
        log.debug(f"issue_external_sync: credential resolve failed: {_e}")
    return ""


def _finish_external_sync_row(row: dict, actual_number, now: float | None = None) -> None:
    from src.domains.runtime.vcs.api_client import _native_issue_number as _nnum
    _actual = _nnum(actual_number)
    _now = _external_sync_now() if now is None else now
    _repo_key = row["repo_key"]
    _no_dispatch = not bool(int(row.get("trigger_pipeline", 1)))
    with db_lock:
        c = _rt_db.cursor()
        _issue_repo.mark_external_sync_synced(
            c, _ISSUE_EXTERNAL_SYNC_TABLE,
            str(_actual), _external_sync_stamp(_now), row["id"])
        _rt_db.commit()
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
    _rows = _claim_external_sync_rows(limit=limit, now=now)
    for _r in _rows:
        try:
            _sync_external_sync_row(_r)
        except Exception as _e:
            log.warning(f"issue_external_sync: tick row {_r.get('id')} crashed: {_e}")
            try:
                _fail_external_sync_row(_r, f"tick_crashed: {str(_e)[:200]}")
            except Exception:
                pass
    return len(_rows)


def retry_failed_issue_sync(now: float | None = None) -> int:
    _ensure_external_sync_table()
    _now = _external_sync_now() if now is None else now
    with db_lock:
        c = _rt_db.cursor()
        _n = _issue_repo.reset_failed_external_sync(
            c, _ISSUE_EXTERNAL_SYNC_TABLE, _external_sync_stamp(_now))
        _rt_db.commit()
    return int(_n)


def _schedule_external_sync_tick(delay: float = 2.0) -> None:
    if not _external_sync_autorun():
        return
    try:
        async def _run_tick():
            await asyncio.sleep(max(0.0, float(delay)))
            await asyncio.to_thread(run_external_sync_tick)
        _t = asyncio.ensure_future(_run_tick())
        _ISSUE_EXTERNAL_SYNC_TASKS.add(_t)
        _t.add_done_callback(_ISSUE_EXTERNAL_SYNC_TASKS.discard)
    except Exception as _e:
        log.warning(f"issue_external_sync: schedule tick failed: {_e}")


def get_external_sync_status(repo_key: str, issue_number) -> dict | None:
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
    except Exception as _e:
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
    from src.domains.mgmt.public import _github_req
    body = {"title": title}
    if body_text:
        body["body"] = body_text
    if assignee:
        body["assignees"] = [assignee]
    return _github_req("POST", f"https://api.github.com/repos/{owner}/{repo}/issues", api_token, body)

def _record_issue_edit(repo_key: str, owner: str, repo: str, issue_num: int,
                       body_text: str, fallback_provider: str) -> None:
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
    import urllib.request as _ur, urllib.error as _uerr, json as _json
    url = f"https://gitcode.com/api/v5/repos/{owner}/{repo}/issues/{issue_num}?access_token={api_token}"
    data = _json.dumps({"body": body_text}).encode()
    req = _ur.Request(url, data=data, headers={"Content-Type": "application/json", "Accept": "application/json"}, method="PATCH")
    try:
        with _ur.urlopen(req, timeout=15) as resp:
            _out = _json.loads(resp.read().decode()) if resp.read else {}
    except Exception:
        raise
    _record_issue_edit(repo_key, owner, repo, issue_num, body_text, "gitcode")
    return _out

def _patch_issue_body_by_card(api_token: str, owner: str, repo: str, issue_num: int, body_text: str,
                              repo_key: str = "", provider: str = ""):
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
    writer = _issue_body_patch_writer(provider)
    return writer(api_token, owner, repo, issue_num, body_text, repo_key)


def _patch_github_issue_body(api_token: str, owner: str, repo: str, issue_num: int, body_text: str,
                             repo_key: str = ""):
    from src.domains.mgmt.public import _github_req
    _out = _github_req("PATCH", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}",
                       api_token, {"body": body_text})
    _record_issue_edit(repo_key, owner, repo, issue_num, body_text, "github")
    return _out

def create_standard_task(repo_key: str, title: str, description: str,
                         bot_token: str, assignee: str = "", labels=None) -> dict:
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
    _dedup_skipped = False
    _dedup_skip_reason = ""
    try:
        issue_num = _find_open_issue_by_title(bot_token, owner, rname, title.strip(),
                                              provider=_provider)
    except RuntimeError as e:
        _dedup_code = _dedup_upstream_status(e)
        _observe_dedup_fail(_dedup_code)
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
            return {"ok": False, "code": 502,
                    "message": f"查重失败：上游返回异常（HTTP {_dedup_code}），请稍后重试"}
        _dedup_skipped = True
        _dedup_skip_reason = _dedup_skip_reason_for(_dedup_code)
        issue_num = None
        log.warning(f"create_standard_task: dedup degraded (dedup_skipped=true, "
                    f"reason={_dedup_skip_reason}) repo={repo_key} — proceed to create, "
                    f"background recheck scheduled")
    created = False
    if issue_num is not None:
        from src.domains.runtime.vcs.api_client import _native_issue_number
        issue_num = _native_issue_number(issue_num)
    else:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _client = VcsApiClient(_provider, bot_token, owner, rname)
        resp = _client.create_issue(title.strip(), (description or "").strip(), assignee=assignee)
        n = None
        if isinstance(resp, dict):
            n = resp.get("number") or resp.get("iid") or resp.get("id")
        if not n:
            return {"ok": False, "code": 502,
                    "message": f"创建 Issue 失败（响应无 issue number）: {str(resp)[:200]}"}
        from src.domains.runtime.vcs.api_client import _native_issue_number as _nin
        issue_num = _nin(n)
        try:
            from src.kernel.outbound_ledger import record_outbound, content_hash_md5
            record_outbound(_provider, repo_key, "issue", str(issue_num), issue_number=str(issue_num),
                            content_hash=content_hash_md5((description or "").strip()))
        except Exception as _le:
            log.warning(f"outbound_ledger record (create_standard_task) failed: {_le}")
        created = True
        try:
            from src.domains.runtime.vcs.api_client import remember_open_issue_title
            remember_open_issue_title(_provider, owner, rname, title.strip(), issue_num)
        except Exception:
            pass
    if _dedup_skipped and created:
        _schedule_post_create_dedup_recheck_thread(bot_token, _provider, owner, rname,
                                                   title.strip(), issue_num)
    task_id = ensure_issue_task(repo_key, issue_num, title.strip(), description or "",
                                assignee=assignee, event_type="onboarding")
    if not task_id:
        return {"ok": False, "code": 500, "message": "任务建档失败"}
    _out = {"ok": True, "issue_id": task_id, "task_id": task_id,
            "issue_number": issue_num, "created": created,
            "message": "任务已创建（Issue 已同步）" if created else "任务已创建（复用已有 Issue）"}
    if _dedup_skipped:
        _out["dedup_skipped"] = True
        _out["dedup_skip_reason"] = _dedup_skip_reason
        _out["message"] += "（查重降级：上游查重暂不可用，已建单并安排后台补查重；如确认重复将自动关单并回链原单）"
    return _out

def _knowledge_warm_budget() -> float:
    try:
        _v = float(os.environ.get("KNOWLEDGE_WARM_BUDGET_SEC", "0.8"))
    except (TypeError, ValueError):
        return 0.8
    return _v if _v > 0 else 0.8


_knowledge_warm_tasks: set = set()


async def _issue_opened_pipeline_trigger(repo_key: str, owner: str, rname: str, issue_num,
                                          title: str, creator_login: str, is_github: bool,
                                          backfill_batch_id: str = "") -> dict:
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
    # Issue #7692：历史回填补发标记（审计/统计区分真实事件与补发事件）。
    if backfill_batch_id:
        _pipe_payload["backfill"] = True
        _pipe_payload["backfill_batch_id"] = backfill_batch_id
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline
    return await asyncio.to_thread(
        run_pipeline, _pipe_json.dumps(_pipe_payload).encode(), _pipe_headers,
        account=repo_key, repo_key_override=repo_key)


def _pending_trigger_event_count(repo_key: str, issue_num) -> int:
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
    with db_lock:
        c = _rt_db.cursor()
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
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT stage, title, created_by, assignee, status, id FROM issue "
                  "WHERE repo_key=? AND issue_number=? "
                  "ORDER BY CASE WHEN stage='created' THEN 0 ELSE 1 END, id LIMIT 1",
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
            _evt_count = _pending_trigger_event_count(repo_key, issue_num)
        if _evt_count:
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": f"Issue #{issue_num} 已有流水线事件，不重复入链"})
        c.execute("UPDATE issue SET stage='vod', owner_agent='vod', no_dispatch=0, "
                  "updated_at=datetime('now') "
                  "WHERE repo_key=? AND issue_number=? AND stage='created' "
                  "AND status NOT IN ('cancelled','completed')",
                  (repo_key, str(issue_num)))
        _claimed = c.rowcount
        _rt_db.commit()
    return _row, _claimed


def _pending_issue_status_row(repo_key: str, issue_num):
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                  (repo_key, str(issue_num)))
        return c.fetchone()


async def trigger_pending_issue_pipeline(repo_key: str, issue_num, actor: str = "",
                                         operator_id: "str | int" = 0,
                                         route_issue_id: int = 0) -> dict:
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    owner, rname = split_owner_repo(repo_key)
    _issue_id = f"#{issue_num}"
    _row, _claimed = await asyncio.to_thread(
        _claim_pending_issue_created, repo_key, issue_num, _issue_id)
    if not _claimed:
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

    try:
        _pipe_result = await _issue_opened_pipeline_trigger(
            repo_key, owner, rname, issue_num, _title, _creator, repo_key.startswith("github:"))
    except Exception as _e:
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
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    _msg = str(exc).lower()
    return "timed out" in _msg or "timeout" in _msg


async def _run_upstream(fn, *args, abandon_after: float = CREATE_UPSTREAM_TIMEOUT, **kwargs):
    return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=abandon_after)


async def _reconcile_created_issue(api_token: str, owner: str, repo: str, title: str,
                                   provider: str = "gitcode") -> int | None:
    try:
        return await _run_upstream(
            _find_open_issue_by_title_vcs, api_token, owner, repo, title,
            provider=provider, max_pages=1, timeout=CREATE_RECONCILE_TIMEOUT,
            abandon_after=CREATE_RECONCILE_TIMEOUT + RECONCILE_ABANDON_GRACE)
    except Exception as e:
        log.warning(f"create reconcile probe failed (report upstream_timeout): {e}")
        return None


def _task_preflight_required() -> bool:
    return str(os.getenv("GRAPE_TASK_PREFLIGHT_REQUIRED", "0")).strip().lower() in (
        "1", "true", "on", "yes")


def _require_task_git_token(repo_key: str, user: dict) -> None:
    if not _task_preflight_required():
        return
    if is_internal(user):
        return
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
    return {
        "action": "opened",
        "issue": {"number": issue_num, "title": title, "user": dict(user)},
        "repository": {"full_name": f"{owner}/{repo}"},
        "sender": dict(user),
    }


def _nested_issue_payload(owner: str, repo: str, issue_num, title: str,
                          assignee_login: str) -> dict:
    return {
        "object_kind": "issue",
        "object_attributes": {"iid": issue_num, "title": title, "action": "open"},
        "project": {"path_with_namespace": f"{owner}/{repo}"},
        "user": {"username": assignee_login} if assignee_login else {},
    }


def _internal_issue_trigger_contract(provider: str, owner: str, repo: str,
                                    issue_num, title: str, assignee_login: str):
    from src.kernel.repo_key import parse_repo_key as _prk
    _provider = provider or (_prk(f"{owner}/{repo}")[0] if owner or repo else "")
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        _card = get_platform_card(_provider)
    except (ImportError, AttributeError) as e:
        log.warning(f"_internal_issue_trigger_contract: platform card code mismatch "
                    f"for provider={_provider!r} ({type(e).__name__}: {e!r}); "
                    f"falling back to default event header")
        _card = None
    except Exception as e:
        log.warning(f"_internal_issue_trigger_contract: no usable platform card for "
                    f"provider={_provider!r} ({type(e).__name__}: {e!r}); "
                    f"falling back to default event header")
        _card = None
    _header_key = getattr(_card, "event_header", "") or f"X-{_provider.capitalize()}-Event"
    _dialect = str(getattr(_card, "webhook_dialect", "") or "")

    _user = {"login": assignee_login} if assignee_login else {}
    if _dialect == "github_web":
        payload = _flat_issue_payload(owner, repo, issue_num, title, _user)
        headers = {"Content-Type": "application/json", _header_key: "issues"}
    elif _dialect == "gitlab_v4":
        payload = _nested_issue_payload(owner, repo, issue_num, title, assignee_login)
        headers = {"Content-Type": "application/json", _header_key: "Issue Hook"}
    else:
        try:
            from src.domains.runtime.vcs.github import GitHubBackend as _GHB
            from src.domains.runtime.vcs.dialects import GenericBackend as _GenericBackend
            from src.domains.runtime.vcs.adapter import get_backend as _get_backend
            _backend = _get_backend(_provider)
        except (ImportError, AttributeError) as e:
            log.warning(f"_internal_issue_trigger_contract: backend code mismatch "
                        f"for provider={_provider!r} ({type(e).__name__}: {e!r}); "
                        f"falling back to nested issue payload")
            _backend = None
        except Exception as e:
            log.warning(f"_internal_issue_trigger_contract: no backend for "
                        f"provider={_provider!r} ({type(e).__name__}: {e!r}); "
                        f"falling back to nested issue payload")
            _backend = None
        if isinstance(_backend, (_GHB, _GenericBackend)):
            payload = _flat_issue_payload(owner, repo, issue_num, title, _user)
            headers = {"Content-Type": "application/json", _header_key: "Issue Hook"}
        else:
            payload = _nested_issue_payload(owner, repo, issue_num, title, assignee_login)
            headers = {"Content-Type": "application/json", _header_key: "issue_opened"}
    payload["_grape_internal_trigger"] = True
    return payload, headers


async def create_task_via_issue(body: TaskCreateBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    if not body.repo_key or not body.title.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库和标题必填"})
    if not (body.description or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "任务描述必填"})
    assert_text_integrity(body.title, body.description)
    repo_key = to_repo_key(body.repo_key)
    _require_task_git_token(repo_key, user)
    from src.domains.runtime.issue_intake import handle_incoming_ticket
    _merged = await asyncio.to_thread(
        handle_incoming_ticket, repo_key, body.title, body.description or "",
        user, shape="task")
    if _merged:
        return _merged
    owner, rname = split_owner_repo(repo_key)
    _is_github = repo_key.startswith("github:")
    from src.kernel.repo_key import parse_repo_key as _prk_d35
    _provider = _prk_d35(repo_key)[0]
    _preauth_token = ""
    _resolver_source = ""
    _token_from_user_fallback = False
    _fell_back = False
    if (is_api_key(user) or is_internal(user)) and user.get("token"):
        _token_val = user["token"]
        if not _token_val.startswith("grape_"):
            _preauth_token = _token_val
    if _preauth_token:
        api_token = _preauth_token
    else:
        from src.domains.runtime.vcs.human_token import user_token as _caller_token_for_repo
        _caller_token = await asyncio.to_thread(_caller_token_for_repo, repo_key, user) or ""
        if _caller_token:
            api_token = _caller_token
            _token_from_user_fallback = True
            _resolver_source = "caller"
            log.info(f"create_task: caller credential hit repo={repo_key}")
        else:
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
                from src.api.deps import get_user_token_for_repo
                api_token = get_user_token_for_repo(repo_key, user["username"],
                                                    user_id=str(user.get("id") or ""))
                _token_from_user_fallback = bool(api_token)
                if api_token:
                    _resolver_source = "caller"
            if not api_token:
                _detail = credential_error_detail_for(_cred, _p_name)
                raise HTTPException(status_code=_detail["code"], detail=_detail)

    _using_user_token = ((not _preauth_token)
                         and (_token_from_user_fallback
                              or _resolver_source in ("caller", "user")))
    assignee = (body.assignee or "").strip()
    _creator_login = user["username"]
    try:
        from src.domains.mgmt.public import list_platform_links
        _provider_name = _provider
        for ident in list_platform_links(user["id"]):
            if ident.get("provider") == _provider_name and ident.get("external_login"):
                _creator_login = ident["external_login"]
                break
    except Exception:
        pass
    _idempotency_key = f"{owner}/{rname}/{body.title.strip()}"
    import uuid as _uuid
    _trace_id = f"tr_{_uuid.uuid4().hex[:16]}"
    _dedup_skipped = False
    _dedup_skip_reason = ""
    try:
        issue_num = await asyncio.to_thread(
            _find_open_issue_by_title, api_token, owner, rname, body.title.strip(),
            provider=_provider, timeout=DEDUP_UPSTREAM_TIMEOUT)
    except RuntimeError as _dedup_err:
        from src.domains.runtime.vcs.token_error import is_auth_error_exc, BOT_TOKEN_INVALID_MSG, GITCODE_USER_TOKEN_INVALID_MSG
        _dedup_code = _dedup_upstream_status(_dedup_err)
        _observe_dedup_fail(_dedup_code)
        log.warning(f"create_task: dedup probe failed (repo={repo_key}, "
                    f"upstream_status={_dedup_code or 'nocode'}): {_dedup_err}")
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
                else:
                    _dedup_err = None
                    _dedup_code = 0
                    log.info(f"create_task: dedup 403 retried with resolver credential "
                             f"(read-only degradation, write identity stays caller) repo={repo_key}")
        if _dedup_err is None:
            pass
        elif is_auth_error_exc(_dedup_err) and _using_user_token:
            from src.domains.runtime.vcs.human_token import refresh_user_token as _refresh_any
            _renewed = await asyncio.to_thread(_refresh_any, user, _provider)
            if _renewed:
                api_token = _renewed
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
                from src.api.oauth_token import reauth_required_detail
                from src.domains.runtime.vcs.token_error import user_token_invalid_msg
                _detail = reauth_required_detail(_provider)
                _detail["message"] = f"查重失败，{user_token_invalid_msg(_provider)}"
                _detail["idempotency_key"] = _idempotency_key
                raise HTTPException(status_code=401, detail=_detail)
        elif is_auth_error_exc(_dedup_err):
            raise HTTPException(status_code=401, detail={"code": 401,
                                                          "error_code": "TOKEN_REJECTED_UPSTREAM",
                                                          "message": f"查重失败，{BOT_TOKEN_INVALID_MSG}",
                                                          "trace_id": _trace_id,
                                                          "idempotency_key": _idempotency_key})
        elif _dedup_code == 403:
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        elif _dedup_code == 429:
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        elif _dedup_is_degradable(_dedup_code):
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
                        raise _dedup_hard_error_for(_dedup_code2, provider=_provider,
                                                    using_user_token=_using_user_token,
                                                    trace_id=_trace_id,
                                                    idempotency_key=_idempotency_key)
                    _dedup_skipped = True
                    _dedup_skip_reason = _dedup_skip_reason_for(_dedup_code2)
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
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
        else:
            raise _dedup_hard_error_for(_dedup_code, provider=_provider, using_user_token=_using_user_token,
                                        trace_id=_trace_id, idempotency_key=_idempotency_key)
    created = False
    if issue_num is not None:
        raise HTTPException(status_code=409, detail={"code": 409,
                                                     "message": f"任务已存在（Issue #{issue_num}），请输入新的任务标题",
                                                     "issue_number": issue_num,
                                                     "idempotency_key": _idempotency_key})
    if issue_num is None:
        if (not _is_github) and assignee:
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
        _scene_for_precheck = body.scene_id if (body.scene_id and body.scene_id != "vod-auto") else ""
        _default_fallback_scene = None
        _default_switch_on = False
        _default_dangling = False
        _scene_is_explicit = bool(_scene_for_precheck)
        if not _scene_for_precheck:
            try:
                from src.domains.mgmt.public import (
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
                    _scene_for_precheck = ""
                if not _scene_for_precheck:
                    try:
                        from src.domains.mgmt.public import resolve_repo_default_scene
                        _resolved_default = resolve_repo_default_scene(repo_key) or {}
                        _scene_for_precheck = str(_resolved_default.get("scene_id") or "")
                        _default_dangling = (not _scene_for_precheck
                                             and bool(_resolved_default.get("configured")))
                    except Exception:
                        pass
                if not _scene_for_precheck and not _default_dangling:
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
        _skip_terminal_sre = bool(body.skip_terminal_sre) and is_internal(user)
        _precheck_skip_sre = bool(
            getattr(body, "precheck_skip_terminal_sre", False)) and is_internal(user)
        if _scene_for_precheck:
            from src.domains.runtime.scene_precheck import precheck_scene, summarize_problems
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
                except Exception as _audit_err:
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
        except Exception as _tr_err:
            log.warning(f"create_task: task-type routing check failed: {_tr_err}")
        _desc_with_attach = (body.description or "").strip()
        _pending_attachments = _attach_list(owner, rname, "pending")
        _attach_md = _attachments_markdown_block(_pending_attachments)
        if _attach_md:
            _desc_with_attach += _attach_md

        async def _reconcile_or_504() -> dict:
            _reconciled_num = await _reconcile_created_issue(
                api_token, owner, rname, body.title.strip(), provider=_provider)
            if _reconciled_num is not None:
                log.info(f"create_task: upstream timeout but issue #{_reconciled_num} exists "
                         f"(reconciled) repo={repo_key} title={body.title.strip()[:80]}")
                return {"number": _reconciled_num, "reconciled": True}
            if _external_sync_enabled():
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
            resp = await _run_upstream(
                _create_issue_unified, api_token, _provider, owner, rname,
                body.title.strip(), _desc_with_attach, assignee=assignee,
                priority=body.priority, issue_type=body.issue_type,
                abandon_after=CREATE_UPSTREAM_TIMEOUT)
        except Exception as _create_err:
            if _is_upstream_timeout(_create_err):
                resp = await _reconcile_or_504()
                _create_err = None
            _err_msg = str(_create_err)
            import re as _re
            from src.domains.runtime.vcs.token_error import extract_http_status_from_exc as _status_of
            _http_code = (_status_of(_create_err) if _create_err is not None else 0) or 0
            if _http_code == 401 and _using_user_token:
                from src.domains.runtime.vcs.human_token import refresh_user_token as _refresh_any
                _renewed = await asyncio.to_thread(_refresh_any, user, _provider)
                if _renewed:
                    api_token = _renewed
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
                        if _is_upstream_timeout(_create_err2):
                            resp = await _reconcile_or_504()
                            _create_err = None
                        else:
                            _create_err = _create_err2
                        _err_msg = str(_create_err2)
                        _http_code = _status_of(_create_err2) or 0
                    else:
                        _create_err = None
            if _create_err is None:
                pass
            elif _http_code == 403:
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
                        _resolver_source = (getattr(_fb, "source", "") or "") if _fb else ""
                        _fell_back = True
                        log.warning(f"create_task: write identity fallback caller -> "
                                    f"{(getattr(_fb, 'source', '') or 'unknown')} repo={repo_key} "
                                    f"title={body.title.strip()[:60]}")
                        try:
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
                        raise HTTPException(status_code=502, detail={
                            "code": 502,
                            "message": f"创建 Issue 失败: {_err_msg[:200]}",
                        })
                    _up_403_parts = _re.split(r'\(403\):\s*', _err_msg, maxsplit=1)
                    _up_403 = _up_403_parts[1].strip() if len(_up_403_parts) > 1 else ''
                    _up_403 = _re.sub(
                        r'(?i)(access_token|refresh_token|token|password|authorization|api[_-]?key|secret[_-]?key|ak|sk)[=:]\s*\S+',
                        r'\1=***', _up_403)[:200]
                    _up_403_low = _up_403.lower()
                    if 'prohibited for model repository and dataset repository' in _up_403_low:
                        raise HTTPException(status_code=403, detail={
                            "code": 403,
                            "message": "创建 Issue 失败：当前仓库类型（如 GitCode Space/模型仓/数据集仓）"
                                       "不支持创建 Issue，请改用普通代码仓发起协作"
                                       + (f"（上游响应: {_up_403}）" if _up_403 else "")
                        })
                    if _up_403 and any(kw in _up_403_low for kw in (
                            'user not found', 'user is not found', 'permission', 'forbidden',
                            'member', 'privilege', 'unauthorized', 'not authorized')):
                        if assignee:
                            raise HTTPException(status_code=403, detail={
                                "code": 403,
                                "message": f"创建 Issue 失败：无权指派 assignee（assignee={assignee}，"
                                           f"非仓库 {owner}/{rname} 成员或无指派权限）。"
                                           f"可不传 assignee（留空由仓库方分派）后重试。",
                                "trace_id": _trace_id,
                                "upstream_detail": _up_403,
                            })
                        raise HTTPException(status_code=403, detail={
                            "code": 403,
                            "message": f"创建 Issue 失败（上游 403）: {_up_403}"
                        })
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
                if _using_user_token:
                    from src.domains.runtime.vcs.token_error import GITCODE_USER_TOKEN_INVALID_MSG
                    if _is_github:
                        raise HTTPException(status_code=401, detail={
                            "code": 401,
                            "error_code": "TOKEN_REJECTED_UPSTREAM",
                            "message": "创建 Issue 失败：GitHub 用户凭据已被上游拒绝（401，已失效或被吊销），"
                                       "请重新绑定 GitHub 账号或改用仓库 Bot Token 后重试",
                        })
                    from src.api.oauth_token import reauth_required_detail
                    from src.domains.runtime.vcs.token_error import user_token_invalid_msg
                    _d = reauth_required_detail(_provider)
                    _d["message"] = f"创建 Issue 失败：{user_token_invalid_msg(_provider)}"
                    raise HTTPException(status_code=401, detail=_d)
                from src.domains.runtime.vcs.token_error import BOT_TOKEN_INVALID_MSG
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
        if isinstance(resp, dict) and resp.get("external_sync"):
            return resp
        n = None
        if isinstance(resp, dict):
            n = resp.get("number") or resp.get("iid") or resp.get("id")
        if not n:
            raise HTTPException(status_code=502, detail={"code": 502,
                                                         "message": f"创建 Issue 失败（响应无 issue number）: {str(resp)[:200]}"})
        from src.domains.runtime.vcs.api_client import _native_issue_number
        issue_num = _native_issue_number(n)
        # Issue #7088：字段是否真的落地只能以回读为准（上游对不支持的字段可能
        # 200 静默忽略）。先算出不一致，等台账入账/建档之后再抛 422——已建单
        # 不能脱离台账与建档，否则重试有重复建单风险。
        from src.domains.runtime.vcs.issue_create_fields import (
            issue_body_not_applied_detail, issue_field_not_applied_detail,
            normalize_issue_body, verify_issue_create_result)
        _verification = None
        if (body.priority is not None or body.issue_type
                or normalize_issue_body(_desc_with_attach)):
            from src.domains.runtime.vcs.api_client import VcsApiClient as _VcsRb
            _rb_client = _VcsRb(_provider, api_token, owner, rname)
            _verification = await asyncio.to_thread(
                verify_issue_create_result, issue_num,
                sent_body=_desc_with_attach,
                priority=body.priority,
                issue_type=body.issue_type,
                read_issue=lambda: _rb_client.get_issue(issue_num),
                update_body=lambda: _rb_client.update_issue_body(
                    issue_num, _desc_with_attach, title=body.title.strip()),
                warn=lambda _msg: log.warning(
                    f"create_task {owner}/{rname}#{issue_num}: {_msg}"))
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
        _no_dispatch = not bool(getattr(body, "trigger_pipeline", True))
        if _no_dispatch:
            persist_issue_no_dispatch(repo_key, issue_num, assignee=assignee,
                                      title=body.title.strip(),
                                      description=body.description or "",
                                      creator=_creator_login)
        # Issue #7088：台账/建档已落地，此时才抛回读不一致，已建单可按号对账。
        if _verification and _verification.field_problem:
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
                detail=issue_field_not_applied_detail(
                    issue_num, _verification.field_problem))
        if _verification and _verification.body_problem:
            try:
                from src.kernel.repo_key import to_repo_key, um_column_for_repo
                from src.domains.runtime.public import ensure_issue_card
                ensure_issue_card(
                    to_repo_key(repo_key), str(issue_num), assignee or "",
                    um_column_for_repo(repo_key),
                    title=body.title.strip(), description=body.description or "",
                    creator=_creator_login)
            except Exception as _card_err:
                log.warning(f"create_task: issue card ensure on body mismatch failed "
                            f"{repo_key}#{issue_num}: {_card_err}")
            raise HTTPException(
                status_code=422,
                detail=issue_body_not_applied_detail(
                    issue_num, _verification.body_problem,
                    compensated=_verification.body_compensated))
        # Issue #3250：把新标题写回查重索引，批量造单后续不必再翻页
        try:
            from src.domains.runtime.vcs.api_client import remember_open_issue_title
            remember_open_issue_title(_provider, owner, rname, body.title.strip(), issue_num)
        except Exception:
            pass
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        _pending_atts = _attach_list(owner, rname, "pending")
        if _pending_atts:
            for _att in _pending_atts:
                _fname = _att["filename"]
                if _storage:
                    _old_key = _attach_obs_key(owner, rname, "pending", _fname)
                    _new_key = _attach_obs_key(owner, rname, str(issue_num), _fname)
                    _data = _storage.read_bytes(_old_key)
                    if _data:
                        _storage.save_bytes(_new_key, _data)
                        _storage.delete_object(_old_key)
                else:
                    _old_path = os.path.join(_attach_base_dir(owner, rname, "pending"), _fname)
                    _new_dir = _attach_base_dir(owner, rname, str(issue_num))
                    os.makedirs(_new_dir, exist_ok=True)
                    try:
                        os.rename(_old_path, os.path.join(_new_dir, _fname))
                    except Exception as _e:
                        log.warning(f"attachment file rename failed: {_e}")
            try:
                _archived_atts = _attach_list(owner, rname, str(issue_num),
                                                expires=_ATTACH_SYNC_URL_EXPIRES)
                if _archived_atts:
                    _new_body = ((body.description or "").strip()
                                 + _attachments_markdown_block(_archived_atts))
                    from src.domains.runtime.vcs.api_client import VcsApiClient
                    _vcs = VcsApiClient(_provider, api_token, owner, rname)
                    await asyncio.to_thread(
                        _vcs.update_issue_body, _native_issue_number(issue_num),
                        _new_body, title=body.title.strip())
                    log.info(f"attachment body links rewritten: {owner}/{rname}/#{issue_num} "
                             f"({len(_archived_atts)} attachments)")
            except Exception as _e:
                log.warning(f"attachment body link rewrite failed {owner}/{rname}/#{issue_num}: {_e}")
    if _dedup_skipped and created:
        _schedule_post_create_dedup_recheck(api_token, _provider, owner, rname,
                                            body.title.strip(), issue_num,
                                            trace_id=_trace_id)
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
            _route_info["scene_source"] = "explicit"
        else:
            # 无显式场景 → 仓库默认场景兜底（与 dashboard 共用同一 resolver；未配置则保持空，走智能推荐）
            try:
                from src.domains.mgmt.public import resolve_repo_default_scene
                _resolved_scene = resolve_repo_default_scene(repo_key) or {}
                _scene_to_write = str(_resolved_scene.get("scene_id") or "")
                _route_info["scene_source"] = str(_resolved_scene.get("source") or "")
            except Exception as _re:
                log.warning(f"create_task: resolve_repo_default_scene failed: {_re}")
                _scene_to_write = ""
                _route_info["scene_source"] = ""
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
                        try:
                            from src.domains.runtime.event_store import append_skipped_event
                            _dec = _sel.get("decision") or {}
                            append_skipped_event(
                                repo_key, "issue_created", "task_type_no_matching_scene",
                                detail=(f"phase={_dec.get('phase') or 'scene_routing'} "
                                        f"prefix={_route_info.get('prefix')} "
                                        f"required={_route_info.get('required')} "
                                        f"scene={_scene_to_write or '-'}"))
                        except Exception as _audit_err:
                            log.warning(f"create_task: no_match audit failed: {_audit_err}")
                except Exception as _trsel_err:
                    log.warning(f"create_task: task-type scene select failed: {_trsel_err}")
    except Exception as _e:
        log.warning(f"create_task: load scene routing failed: {_e}")
    _auto_subtask_mode = 0
    if body.scene_id and body.scene_id != "vod-auto":
        try:
            from src.domains.mgmt.public import _query_scene_by_id
            _scene_obj = _query_scene_by_id(body.scene_id, repo_key=repo_key)
            if _scene_obj:
                _nodes = _scene_obj.get("nodes", []) or []
                _issue_skill = next((n.get("skill", "") for n in _nodes if n.get("id") == "issue"), "")
                if _issue_skill == "issue-multitask":
                    _auto_subtask_mode = 1
                    log.info(f"Auto multi-task mode: scene={body.scene_id} issue skill=issue-multitask")
        except Exception as _e:
            log.warning(f"Auto multi-task detection failed: {_e}")

    _no_dispatch = not bool(getattr(body, "trigger_pipeline", True))
    task_id, _task_created = ensure_issue_task(
        repo_key, issue_num, body.title.strip(), body.description or "", assignee=assignee,
        subtask_mode=_auto_subtask_mode,
        owner_user_id=str(user.get("id") or ""),
        creator=_creator_login,
        no_dispatch=_no_dispatch,
        return_created=True)
    if not task_id:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "任务建档失败"})
    # A14: restore created semantics — if ensure_issue_task reused an existing
    # task (_task_created=False), created must be False to avoid triggering
    # pipelines/error receipts on reuse.
    created = created and _task_created
    # Issue #7714：过程/监控类单挂靠目标任务单，目标 PR 终态时由终态事件自动收尾。
    try:
        from src.domains.runtime.issue_intake import classify_process_issue, attach_process_followup
        _intake_proc = classify_process_issue(body.title, body.description or "")
        if _intake_proc.get("is_process"):
            attach_process_followup(
                repo_key, issue_num, body.title, body.description or "")
    except Exception as _att_e:  # noqa: BLE001 - 挂靠失败不阻断建单
        log.warning(f"create_task: attach process followup failed "
                    f"repo={repo_key} issue=#{issue_num}: {_att_e}")
    # Issue #8228: write scene fields only AFTER ensure_issue_task has created the
    # issue row. set_issue_scene(ensure_row=True) used to pre-create the row before
    # ensure_issue_task, making _task_created False and flipping `created` to False
    # (pipeline trigger was skipped -> no issue_opened event / no agent_tasks row).
    try:
        if _scene_to_write:
            from src.api.session_store import set_issue_scene
            from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
            scene_uid = resolve_scene_owner_uid(
                repo_key, _scene_to_write, candidates=(_creator_login,),
                preferred_uid=_repo_user_id(repo_key, issue_creator=_creator_login)) or None
            set_issue_scene(repo_key, f"#{issue_num}", _scene_to_write, scene_user_id=scene_uid)
            _scene_written = _scene_to_write
            log.info(f"create_task: scene={_scene_to_write} set for #{issue_num} uid={scene_uid or 'preserve'}"
                     + ("" if (body.scene_id and body.scene_id != "vod-auto") else " (repo default fallback)"))
        if str(getattr(body, "scene_name", "") or "").strip():
            try:
                from src.api.session_store import set_operator_scene_name
                set_operator_scene_name(repo_key, f"#{issue_num}", body.scene_name)
            except Exception as _osn:
                log.warning(f"create_task: persist operator scene name failed: {_osn}")
    except Exception as _e:
        log.warning(f"create_task: set_issue_scene failed: {_e}")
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
    if _auto_subtask_mode:
        try:
            from src.api.session_store import set_subtask_mode
            set_subtask_mode(repo_key, f"#{issue_num}", True)
        except Exception as _e:
            log.warning(f"create_task: set_subtask_mode failed: {_e}")
        try:
            _marker = "\n\n---\n[multi-task-mode] 本任务启用多任务模式，将由 Issue Agent 自动判断是否拆分为子任务执行。"
            await asyncio.to_thread(
                _patch_issue_body_marker, api_token, _provider, owner, rname, issue_num,
                (body.description or "") + _marker, repo_key)
        except HTTPException:
            raise
        except Exception as _e:
            log.warning(f"create_task: patch issue body for multi-task-mode failed: {_e}")

    _trigger_pipeline = bool(getattr(body, "trigger_pipeline", True))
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
            set_issue_stage(repo_key, f"#{issue_num}", "vod", "vod", assignee=assignee or "")
            import json as _pipe_json
            _assign = _creator_login or ""
            _pipe_payload, _pipe_headers = _internal_issue_trigger_contract(
                _provider, owner, rname, issue_num, body.title.strip(), _assign)
            _pipe_payload["_grape_internal_trigger"] = True
            from src.domains.runtime.pipeline.event_pipeline import run_pipeline
            import asyncio as _aio2132
            try:
                from src.domains.runtime.engine.service import warm_knowledge_cache
                _warm = _aio2132.ensure_future(
                    _aio2132.to_thread(warm_knowledge_cache, repo_key,
                                       agent_type="", issue_id=f"{issue_num}"))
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
    from src.domains.runtime.vcs.human_token import identity_label as _identity_of
    if _preauth_token:
        _cred_identity = "service"
    elif _token_from_user_fallback:
        _cred_identity = "caller"
    else:
        _cred_identity = _identity_of(_resolver_source)
    _identity_fallback = bool(_fell_back)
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
             "scene_source": str((_route_info or {}).get("scene_source") or ""),
             "scene_name": _create_scene_name,
             "scene_name_source": _create_scene_name_source,
             "credential_identity": _cred_identity,
             "identity_fallback": _identity_fallback,
             "trigger_pipeline": bool(_trigger_pipeline),
             "idempotency_key": _idempotency_key,
             "message": ("任务已创建（挂单，未触发流水线）" if (created and not _trigger_pipeline)
                         else ("任务已创建，Issue 已同步" if created else "任务已创建（复用已有 Issue）"))}
    try:
        from src.domains.runtime.task_type_routing import route_echo
        _echo = route_echo(body.title.strip(), _scene_written, repo_key)
        _resp["scene_id"] = _echo.get("scene_id", "")
        _resp["node_chain"] = _echo.get("node_chain", [])
        _resp["routing"] = {
            "mode": (_route_info or {}).get("mode", "auto"),
            "scene_source": str((_route_info or {}).get("scene_source") or ""),
            "task_prefix": _echo.get("task_prefix", ""),
            "required_nodes": _echo.get("required_nodes", []),
            "missing_nodes": _echo.get("missing_nodes", []),
            "constraint_ok": _echo.get("constraint_ok", True),
            "auto_routed_from": (_route_info or {}).get("auto_routed_from", ""),
        }
        if (_route_info or {}).get("matched_scenes"):
            _resp["routing"]["candidate_scenes"] = _route_info["matched_scenes"]
    except Exception as _echo_err:
        log.warning(f"create_task: route echo failed: {_echo_err}")
    if _dedup_skipped:
        _resp["dedup_skipped"] = True
        _resp["dedup_skip_reason"] = _dedup_skip_reason
        _resp["trace_id"] = _trace_id
        _resp["message"] += "（查重降级：上游查重暂不可用，已建单并安排后台补查重；如确认重复将自动关单并回链原单）"
    return _resp

_ATTACH_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

_ATTACH_SYNC_URL_EXPIRES = 10 * 365 * 24 * 3600

_ATTACH_DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".md", ".txt", ".csv", ".json", ".yaml", ".yml"}

_ATTACH_CODE_EXTS = {".py", ".ts", ".java", ".go", ".rs", ".c", ".cpp", ".h", ".sh", ".sql", ".tf", ".dockerfile"}

_ATTACH_ARCHIVE_EXTS = {".zip", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".7z"}

_ATTACH_ALL_EXTS = _ATTACH_IMAGE_EXTS | _ATTACH_DOC_EXTS | _ATTACH_CODE_EXTS | _ATTACH_ARCHIVE_EXTS

_ATTACH_MAX_SIZE = (int(os.environ.get("ATTACH_MAX_SIZE_MB", "200")) * 1024 * 1024
                    )

def _attach_obs_key(owner: str, repo: str, issue_number, filename: str) -> str:
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    return f"{prefix}/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"

def _attach_base_dir(owner: str, repo: str, issue_number) -> str:
    return os.path.join(WORKSPACE_DIR, "..", "data", "issue_attachments", owner, repo, str(issue_number))

_ATTACH_URL_EXPIRES = 7 * 24 * 3600
_ATTACH_STORAGE_UNSET = object()


def _attach_url(owner: str, repo: str, issue_number, filename: str, *,
                expires: int = _ATTACH_URL_EXPIRES,
                storage=_ATTACH_STORAGE_UNSET) -> str:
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
    from src.domains.runtime.storage import get_storage
    storage = get_storage()
    if storage:
        key = _attach_obs_key(owner, repo, issue_number, filename)
        storage.save_bytes(key, content)
        url = _attach_url(owner, repo, issue_number, filename, storage=storage)
        log.info(f"Attachment saved to OBS: {key} ({len(content)} bytes)")
        return url
    attach_dir = _attach_base_dir(owner, repo, issue_number)
    os.makedirs(attach_dir, exist_ok=True)
    fpath = os.path.join(attach_dir, filename)
    with open(fpath, "wb") as f:
        f.write(content)
    return _attach_url(owner, repo, issue_number, filename, storage=None)

def _attach_delete(owner: str, repo: str, issue_number, filename: str) -> bool:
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
    if not rel or rel.endswith("/"):
        return ""
    return rel.rsplit("/", 1)[-1]

def _attach_items(owner: str, repo: str, issue_number, *,
                  storage=_ATTACH_STORAGE_UNSET) -> list[dict]:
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
    return len(_attach_items(owner, repo, issue_number))

def _attach_issue_dirs(issue_number) -> list[str]:
    return [str(issue_number)] if issue_number else ["pending"]

def _attach_expires_at(expires: int) -> str:
    if not expires or int(expires) <= 0:
        return ""
    from datetime import datetime as _dt, timedelta, timezone as _tz
    return (_dt.now(_tz.utc) + timedelta(seconds=int(expires))).isoformat()


def _attach_list(owner: str, repo: str, issue_number, *,
                 expires: int = _ATTACH_URL_EXPIRES,
                 materialize_meta: bool = False) -> list[dict]:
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
    except Exception as e:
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
        return _attach_url(owner, repo, issue_number, m.group("fname"),
                           expires=expires)

    return _ATTACH_PATH_REL_PENDING_RE.sub(_repl_rel, rewritten)


_ATTACH_BODY_REPAIR_SEEN: set = set()
_ATTACH_BODY_REPAIR_INFLIGHT: set = set()
_ATTACH_BODY_REPAIR_LOCK = threading.Lock()
_ATTACH_BODY_REPAIR_MAX = 5000


def _attach_repair_reserve(key) -> bool:
    with _ATTACH_BODY_REPAIR_LOCK:
        if key in _ATTACH_BODY_REPAIR_SEEN or key in _ATTACH_BODY_REPAIR_INFLIGHT:
            return False
        if len(_ATTACH_BODY_REPAIR_SEEN) > _ATTACH_BODY_REPAIR_MAX:
            _ATTACH_BODY_REPAIR_SEEN.clear()
        _ATTACH_BODY_REPAIR_INFLIGHT.add(key)
        return True


def _attach_repair_finish(key, done: bool) -> None:
    with _ATTACH_BODY_REPAIR_LOCK:
        _ATTACH_BODY_REPAIR_INFLIGHT.discard(key)
        if done:
            _ATTACH_BODY_REPAIR_SEEN.add(key)


def repair_issue_pending_attachment_links(repo_key: str, owner: str, repo: str,
                                          issue_number, provider: str = "",
                                          token: str = "") -> bool:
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


_PENDING_REDIRECT_CACHE_MAX = 1024


def _pending_redirect_cache_put(key, target) -> None:
    _ttl = _PENDING_REDIRECT_TTL_HIT if target else _PENDING_REDIRECT_TTL_MISS
    with _PENDING_REDIRECT_LOCK:
        _PENDING_REDIRECT_CACHE[key] = (time.time(), target, _ttl)
        if len(_PENDING_REDIRECT_CACHE) > _PENDING_REDIRECT_CACHE_MAX:
            for _k in list(_PENDING_REDIRECT_CACHE)[:len(_PENDING_REDIRECT_CACHE) // 2]:
                _PENDING_REDIRECT_CACHE.pop(_k, None)


def resolve_pending_attachment_redirect(owner: str, repo: str, filename: str):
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
    try:
        from src.kernel.repo_key import parse_repo_key
        _prov, owner, rname = parse_repo_key(repo_key)
        _att = dict(attachment) if isinstance(attachment, dict) else {}
        _url = str(_att.get("url") or "")
        if _url:
            try:
                from src.domains.runtime.storage import get_storage
                _storage = get_storage()
                if _storage:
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
        from src.domains.mgmt.public import get_repo_token_with_refresh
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
    last = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    ext = os.path.splitext(last)[1].lower()
    if ext in _ATTACH_IMAGE_EXTS:
        return ext
    ct_map = {"image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
              "image/svg+xml": ".svg", "image/bmp": ".bmp"}
    return ct_map.get(content_type, ".png")

def _collect_issue_user_images(owner: str, repo: str, issue_number, texts, repo_key: str = "") -> dict:
    from src.domains.runtime.vcs.api_client import (extract_gitcode_user_image_urls, USER_IMAGE_MAX_COUNT)

    def _classify(u: str, content_type: str):
        return (None, _user_image_ext(u, content_type))

    return _collect_authed_attachments(
        owner, repo, issue_number, texts, repo_key,
        extract_urls=extract_gitcode_user_image_urls,
        download_method="download_user_image", max_count=USER_IMAGE_MAX_COUNT,
        classify=_classify, filename_prefix="user-image")


def _get_task_issue_info(task_id: int) -> tuple[str, int, str] | None:
    with db_lock:
        c = _rt_db.cursor()
        row = _issue_repo.select_task_issue_info(c, task_id)
    if not row:
        return None
    return row[0], row[1], row[2] or ""

def _find_agent_task_ids(repo_key: str, issue_number) -> list[str]:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key)
    iid = str(issue_number).strip()
    if not iid.startswith("#"):
        iid = "#" + iid
    with db_lock:
        c = _rt_db.cursor()
        return _issue_repo.select_agent_task_ids(c, rk, iid)

def _build_assignee_filter(assignees: str, clauses: list, params: list):
    _list = [a.strip() for a in (assignees or "").split(",") if a.strip()]
    if len(_list) == 1:
        clauses.append("assignee=?")
        params.append(_list[0])
    elif len(_list) > 1:
        clauses.append(f"assignee IN ({','.join('?' * len(_list))})")
        params.extend(_list)

def _build_creator_filter(creators: str, clauses: list, params: list):
    _list = [a.strip() for a in (creators or "").split(",") if a.strip()]
    if len(_list) == 1:
        clauses.append("created_by=?")
        params.append(_list[0])
    elif len(_list) > 1:
        clauses.append(f"created_by IN ({','.join('?' * len(_list))})")
        params.extend(_list)


ISSUES_PER_PAGE_MAX = 100


def issues_default_per_page() -> int:
    raw = (os.environ.get("ISSUES_DEFAULT_PER_PAGE") or "").strip()
    if not raw:
        return 20
    try:
        val = int(raw)
    except ValueError:
        return 20
    return max(0, min(ISSUES_PER_PAGE_MAX, val))


def resolve_issues_page_params(page, per_page) -> tuple[int, int]:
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


def issues_full_list_max_rows() -> int | None:
    """Env-required full-list guard limit; unset/invalid -> None (route fails closed 503)."""
    raw = (os.environ.get("ISSUES_FULL_LIST_MAX_ROWS") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value >= 0 else None
    except ValueError:
        return None


def _batch_fetch_pr_issue_keys(keys: list) -> set:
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

_EVENT_STATUS_ALIASES = {"takeover": "running"}


def _scene_nodes_for(repo_key: str, scene_id: str) -> list:
    if not scene_id:
        return []
    try:
        from src.domains.mgmt.public import get_pipeline_config
        _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        return [n for n in ((_cfg or {}).get("nodes") or []) if isinstance(n, dict)]
    except Exception as e:
        log.warning(
            f"agent_statuses scene nodes resolve failed (repo={repo_key}, scene={scene_id}): {e}")
        return []


def _agent_status_candidates(issue_events: list, agent_type: str) -> list:
    if not agent_type:
        return []
    from src.domains.runtime.pipeline_status import DEDUP_LEFTOVER_STATUSES
    _skip = set(DEDUP_LEFTOVER_STATUSES) | {"skipped_takeover"}
    return [e for e in issue_events if e[2] == agent_type and str(e[3] or "") not in _skip]


def _batch_fetch_agent_statuses(keys: list, scene_ids: dict | None = None,
                                stages: dict | None = None) -> dict:
    from src.domains.runtime.routes.pipeline import AGENT_ORDER, AGENT_LABELS, STAGE_STATUS_MAP
    from src.domains.runtime.pipeline_status import (
        DONE_STAGES, STATUS_CANCELLED, STATUS_COMPLETED, STATUS_SKIPPED)

    out: dict = {}
    if not keys:
        return out

    _scene_ids = scene_ids or {}
    _stages = stages or {}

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

    _events_by_key: dict = {}
    for row in _all_rows:
        _key = (row[0], row[1])
        _events_by_key.setdefault(_key, []).append(row)

    _nodes_cache: dict = {}
    for key in keys:
        _issue_events = _events_by_key.get(key, [])
        _rk = key[0]
        _scene_id = str(_scene_ids.get(key) or "").strip()
        _scene_key = (_scene_id, _rk)
        if _scene_key not in _nodes_cache:
            _nodes_cache[_scene_key] = _scene_nodes_for(_rk, _scene_id)
        _nodes = _nodes_cache[_scene_key]
        if not _nodes:
            _nodes = [{"id": a, "tag": a, "name": AGENT_LABELS[i]}
                      for i, a in enumerate(AGENT_ORDER)]
        _is_done = str(_stages.get(key) or "") in DONE_STAGES
        _statuses = []
        for _node in _nodes:
            _agent = str(_node.get("id") or "").strip() or str(_node.get("tag") or "").strip()
            if not _agent:
                continue
            _tag = str(_node.get("tag") or "").strip()
            _label = str(_node.get("name") or "").strip() or _agent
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
                _latest = _agent_events[-1]
                _raw_status = _latest[3] or "pending"
                _status = _EVENT_STATUS_ALIASES.get(_raw_status, _raw_status)
                _status_num = STAGE_STATUS_MAP.get(_status, 0)
                if _is_done and _status_num == STATUS_CANCELLED:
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
                    _row["raw_status"] = _raw_status
                    _row["takeover"] = True
                _statuses.append(_row)
        out[key] = _statuses

    return out

def get_handoff_targets(repo_key: str, issue_number: int, current_scene_id: str = "") -> dict:
    from src.domains.mgmt.public import get_scenes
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

_STAGE_EMPTY_WARNED_MAX = 2048
_stage_empty_warned: set = set()


def _warn_stage_empty_once(repo_key: str, issue_number, exit_name: str = "mine/query_tasks") -> None:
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
    if not raw_carried:
        return ""
    try:
        import json as _json
        _cc = _json.loads(raw_carried) if isinstance(raw_carried, str) else raw_carried
        if isinstance(_cc, dict):
            return str(_cc.get("operator_scene_name") or "").strip()
    except Exception as _e:
        log.debug(f"operator_scene_name parse failed: {_e}")
    return ""


def _nicknames_by_usernames(usernames) -> dict:
    try:
        from src.domains.mgmt.public import nicknames_by_usernames
        return nicknames_by_usernames(usernames)
    except Exception as e:
        log.warning(f"_nicknames_by_usernames failed: {e}")
        return {}


def _query_tasks(where: str, params: list, order_by: str, include_user_id: bool = False,
                 limit: int = None, offset: int = 0) -> list[dict]:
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
            if _is_search_timeout_error(e):
                raise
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
    _nick_map = _nicknames_by_usernames(
        [name for r in rows for name in (r[1], r[14])])

    _repo_default_scene: dict[str, str] = {}
    for idx, r in enumerate(rows):
        _rk = _keys[idx][0]
        if _rk in _repo_default_scene:
            continue
        try:
            from src.domains.mgmt.public import get_repo_scene
            _repo_default_scene[_rk] = get_repo_scene(_rk) or ""
        except Exception:
            _repo_default_scene[_rk] = ""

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
        _is_synthetic = _is_synthetic_ident(r[3])
        if _is_synthetic:
            _stage = _SYNTHETIC_STAGE
        elif not _stage:
            _warn_stage_empty_once(_rk, r[3])
            _stage = "vod"
        if _issue_scene_id:
            _scene_id = _issue_scene_id
            _scene_source = "vod"
        else:
            _scene_id = _repo_default_scene.get(_rk, "")
            _scene_source = "repo_default"
        _op_scene_name = _operator_scene_name(r[_carried_idx] if len(r) > _carried_idx else "")
        _scene_name, _scene_name_source = _scene_name_cache.get(
            (_scene_id, _rk, _op_scene_name), ("", "none"))
        _has_running_agent = bool(r[3]) and _stage in ("vod", "issue", "coding", "qa", "sre") and ((_rk, _issue_id) in _running)
        _issue_number = _native_issue_number(r[3])
        _status_text = issue_status_text(r[7])
        if _is_synthetic:
            _card_number = synthetic_card_ref(r[3], r[0])
            _card_state = "synthetic"
        else:
            _card_number = _issue_number
            _card_state = ("closed" if _status_text in _ISSUE_TERMINAL_STATUSES
                           else "open")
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
            "creator": r[14] or "",
            "creator_nickname": _nick_map.get((r[14] or "").strip().lower(), ""),
            "assignee_nickname": _nick_map.get((r[1] or "").strip().lower(), ""),
            "org_id": r[15] or "",
            "scene_id": _scene_id,
            "scene_name": _scene_name,
            "scene_name_source": _scene_name_source,
            "scene_source": _scene_source,
            "stage": _stage,
            "is_synthetic": _is_synthetic,
            "synthetic_kind": _synthetic_kind(r[3]),
            "is_running": _has_running_agent,
            "agent_statuses": _agent_status_map.get((_rk, _issue_id), []),
            "is_pr": (_rk, _issue_id) in _pr_issue_keys,
            "vcs_exists": bool(r[_vcs_idx]) if r[_vcs_idx] is not None else True,
            "vcs_checked_at": r[_vcs_idx + 1] or "",
            "is_vcs_deleted": (r[_vcs_idx] == 0 and bool(r[_vcs_idx + 1])),
            "vcs_check": ("missing" if (r[_vcs_idx] == 0 and r[_vcs_idx + 1])
                          else ("ok" if r[_vcs_idx + 1] else "unavailable")),
        }
        if include_user_id:
            item["user_id"] = r[16] or 0
        tasks_out.append(item)
    return tasks_out

from src.domains.runtime.vcs.api_client import _native_issue_number

def _mirror_repo_keys(repo_key: str) -> "list[str]":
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
        return _mgmt_public_mirror.repo_keys_existing_any(cands)
    except Exception as e:
        log.warning(f"find mirrors for {repo_key} failed: {e}")
        return []

def _notify_done(repo_key: str, issue_number: int, text: str) -> None:
    try:
        from src.domains.runtime.im.notify import notify_issue_event
        notify_issue_event(repo_key, issue_number or 0, "done", text)
    except Exception as _e:
        log.warning(f"[im-notify] done notify failed {repo_key}#{issue_number}: {_e}")

def _is_auto_transferred_attachment(name: str) -> bool:
    if not name:
        return False
    return name.startswith(_AUTO_TRANSFER_PREFIXES)

def _cleanup_auto_transferred_attachments(repo_key: str, issue_number) -> int:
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


_COMMENT_ATTACHMENT_FILENAME_PREFIX = "user-comment-attachment-"
_COMMENT_ATTACHMENT_ALLOWED_EXTS = _ATTACH_ALL_EXTS - {".html"}
_COMMENT_ATTACHMENT_META_OBJECT = "issue_comment_attachment_meta"


def parse_comment_attachment_links(text: "str | None") -> list[dict]:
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
    from src.domains.runtime.vcs.api_client import _attachment_ext
    return _attachment_ext(original_name, content_type,
                           allowed_exts=_COMMENT_ATTACHMENT_ALLOWED_EXTS)


def _comment_attachment_filename(comment_id: str, file_key: str, original_name: str,
                                 ext: str) -> str:
    import hashlib
    _full = "\x00".join((str(comment_id or ""), str(file_key or ""), str(original_name or "")))
    _digest = hashlib.sha256(_full.encode("utf-8")).hexdigest()[:8]
    cid = re.sub(r"[^A-Za-z0-9_.-]", "_", str(comment_id or "0"))[:48]
    fkey = re.sub(r"[^A-Za-z0-9_.-]", "_", str(file_key or "0"))[:48]
    stem = os.path.splitext(original_name or "")[0]
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", stem)[:60] or "attachment"
    return f"{_COMMENT_ATTACHMENT_FILENAME_PREFIX}{cid}-{fkey}-{stem}-{_digest}{ext}"


def _comment_attachment_proxy_url(owner: str, repo: str, source_url: str) -> str:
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
        log.warning(f"comment attachment proxy sign failed: {e}")
        return ""
    return (f"{base}/api/issues/{owner}/{repo}/comment-attachments/proxy"
            f"?url={quote(source_url or '', safe='')}&exp={exp}&sig={sig}")


def _comment_attachment_meta_key(owner: str, repo: str, issue_number) -> str:
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    return f"{prefix}/{_COMMENT_ATTACHMENT_META_OBJECT}/{owner}/{repo}/{issue_number}.json"


def _load_comment_attachment_meta(owner: str, repo: str, issue_number) -> dict:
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
    return {
        "url": item.get("url", ""),
        "comment_id": item.get("comment_id", ""),
        "reason": reason,
        "proxy_url": _comment_attachment_proxy_url(owner, repo, item.get("url", "")),
    }


def _comment_attachment_ok_item(entry: dict, url: str, size, reused: bool = False) -> dict:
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
    from src.domains.runtime.vcs.api_client import (
        USER_ATTACHMENT_IMAGE_EXTS, USER_ATTACHMENT_VIDEO_EXTS,
        USER_ATTACHMENT_MAX_SIZE, USER_ATTACHMENT_TIMEOUT,
    )
    _raw_ext = os.path.splitext(p["original_name"] or "")[1].lower()
    if _raw_ext in USER_ATTACHMENT_IMAGE_EXTS or _raw_ext in USER_ATTACHMENT_VIDEO_EXTS:
        return {"skip": True}
    if _raw_ext and _raw_ext not in _COMMENT_ATTACHMENT_ALLOWED_EXTS:
        return {"failed": _comment_attachment_failed(owner, repo, p, "unsupported file type")}

    ext = _comment_attachment_ext(p["original_name"])
    dl = None
    if not ext and not entry.get("filename"):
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
    import hashlib
    import json as _json
    failed = list(result.get("failed") or [])
    err = str(result.get("error") or "")
    if not failed and not err:
        return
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


_AUTO_TRANSFER_PREFIXES = ("user-image-", "user-attachment-", "user-comment-attachment-")

_CANCELLABLE_ISSUE_STATUSES = RESUMABLE_ISSUE_STATUSES
