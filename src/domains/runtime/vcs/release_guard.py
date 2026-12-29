from __future__ import annotations

import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Callable

from src.kernel.config import log
from src.api.auth_caps import is_worker_session

_ANCHOR_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_/.-])issues?\s+(?:#\s*)?(\d+)(?![A-Za-z0-9_])(?!\.\d)"
)
_CHAIN_REF_RE = re.compile(r"\w+#\d+")
_HEADING_RE = re.compile(r"^\s*#+(?:\s|$)")
_REF_TOKEN_RE = re.compile(r"#([0-9A-Za-z_-]+)")
_COLOR_EN = (
    r"(?<![A-Za-z])(?:colou?r|background|foreground|border|fill|stroke|shadow)"
    r"(?![A-Za-z])"
)
_COLOR_ZH = (
    r"(?:色值|颜色|配色|背景色|前景色|底色|主色|文字色|字体色|"
    r"边框色|填充色|描边色|阴影色)"
)
_COLOR_PREFIX_RE = re.compile(
    r"(?i)(?:" + _COLOR_EN + r"\s*[:：=]|" + _COLOR_ZH + r"\s*[:：=]?)\s*$"
)
_COLOR_SUFFIX_RE = re.compile(
    r"(?i)^\s*(?:是|为|系)?\s*[:：=]?\s*(?:" + _COLOR_ZH + r")"
)

_FAIL_OPEN_STATS = {"count": 0}
_FAIL_OPEN_LOCK = threading.Lock()


def _record_fail_open(session_key: str, exc: Exception, mysql_backend) -> None:
    with _FAIL_OPEN_LOCK:
        _FAIL_OPEN_STATS["count"] += 1
        count = _FAIL_OPEN_STATS["count"]
    if mysql_backend is True:
        backend = "mysql"
    elif mysql_backend is False:
        backend = "sqlite"
    else:
        backend = "unknown"
    log.error(
        f"release guard: task issue lookup fail-open (guard disabled) "
        f"count={count} backend={backend} "
        f"session_key={session_key}: {exc}"
    )
    try:
        from src.kernel import release_guard_metrics
        release_guard_metrics.observe_fail_open(backend)
    except Exception as _me:
        log.debug(f"release guard: fail-open metric observe failed: {_me}")


def _fetch_one(conn, sql: str, params):
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return cur.fetchone()
    finally:
        try:
            cur.close()
        except Exception as _ce:
            log.debug(f"release guard: close read cursor failed: {_ce}")


REASON_TARGET = "target"
REASON_ANCHOR = "anchor"
REASON_TITLE = "title"
REASON_RELATED = "related"
REASON_CROSS_REPO = "cross_repo"

REASON_HINTS = {
    REASON_TARGET: "目标 Issue 与当前任务不一致。如确需给父子/姊妹/关联单做协同写入，"
                   "请在同一请求体显式传 allow_cross_issue=true（要求目标单在本仓存在，"
                   "且 token 属本仓会话）；不改用开关时请只写当前任务的单。",
    REASON_ANCHOR: "正文首个锚点 Issue 与当前任务不一致。如为引用他单原文/回填元数据，"
                   "请改写正文主语或在确认内容归属后显式传 allow_cross_issue=true。",
    REASON_TITLE: "标题首个 #N 与当前任务不一致。请核对标题归属后重发，"
                  "或在确认后显式传 allow_cross_issue=true。",
    REASON_RELATED: "关联 Issue 列表未包含当前任务。请核对关联口径，"
                    "或在确认后显式传 allow_cross_issue=true。",
    REASON_CROSS_REPO: "目标 Issue 属于另一个仓库，allow_cross_issue 只对本仓会话生效。"
                       "跨仓归并/转交留痕请走受控入口：同一请求体传 cross_link=true"
                       "（服务端按会话 token 的仓库作用域派生来源仓与本任务 Issue 号），"
                       "或传 source_repo=本任务仓 owner/repo 与 source_issue=本任务 Issue 号；"
                       "服务端核验来源身份并在目标仓探测 Issue 存在性后才放行，"
                       "放行记 grape_t_release_guard_cross_issue_audit。",
}


def reason_hint(reason: str) -> str:
    return REASON_HINTS.get(str(reason or "").strip().lower(), "")


def _as_int(value):
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _strip_chain_refs(text: str) -> str:
    return _CHAIN_REF_RE.sub(" ", text)


def _issue_number_from_ref_token(token: str, prefix: str = "",
                                 suffix: str = "") -> int | None:
    if not token:
        return None
    m = re.fullmatch(r"(\d+)(?:-(.*))?", token)
    if not m:
        return None
    if re.match(r"\.\d", suffix or ""):
        return None
    digits, rest = m.group(1), m.group(2)
    length = len(digits)
    if length in (6, 8):
        return None
    if rest is not None:
        if length == 3:
            return None
        number = int(digits)
        return number if number > 0 else None
    if length == 3 and (
        _COLOR_PREFIX_RE.search(prefix or "") or _COLOR_SUFFIX_RE.search(suffix or "")
    ):
        return None
    number = int(digits)
    return number if number > 0 else None


def _first_issue_ref_match(text: str) -> tuple[int, str] | None:
    source = text or ""
    m = _ANCHOR_RE.search(source)
    if m:
        return int(m.group(1)), m.group(0)
    for m in _REF_TOKEN_RE.finditer(source):
        number = _issue_number_from_ref_token(
            m.group(1), source[:m.start()], source[m.end():])
        if number is not None:
            return number, m.group(0)
    return None


def first_issue_ref(text: str) -> int | None:
    hit = _first_issue_ref_match(text)
    return hit[0] if hit else None


def _first_issue_anchor_match(text: str) -> tuple[int, str] | None:
    body = text or ""
    opening_seen = False
    for line in body.splitlines():
        if line.lstrip().startswith(">"):
            continue
        if not line.strip():
            continue
        is_opening = not opening_seen
        opening_seen = True
        if not (is_opening or _HEADING_RE.match(line)):
            continue
        m = _ANCHOR_RE.search(_strip_chain_refs(line))
        if m:
            return int(m.group(1)), m.group(0)
    return None


def first_issue_anchor(text: str) -> int | None:
    hit = _first_issue_anchor_match(text)
    return hit[0] if hit else None


def _probe_mysql_backend() -> bool:
    try:
        from src.kernel import session_manager as sm
        return bool(sm._is_mysql_backend())
    except Exception:
        return False


_PROBE_TIMEOUT = 5.0


def _runtime_read(session_key: str, fn):
    try:
        from src.kernel import session_manager as sm
    except Exception as e:
        log.warning(f"release guard: session_manager unavailable: {e}")
        raise
    mysql_backend = False
    try:
        mysql_backend = bool(sm._is_mysql_backend())
    except Exception as e:
        log.warning(f"release guard: db backend probe failed, assume sqlite: {e}")
    db_path = "" if mysql_backend else str(getattr(sm, "_db_path", "") or "")
    if db_path and os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=_PROBE_TIMEOUT)
            try:
                return fn(conn), "sqlite"
            finally:
                conn.close()
        except Exception as e:
            log.warning(f"release guard: sqlite fastpath unavailable, "
                        f"fall through to domain route ({session_key}): {e}")
    from src.kernel import db_registry
    from src.kernel.db import t_runtime

    own_dsn = db_registry.uses_own_dsn("runtime")
    domain_conn = db_registry.domain_db("runtime")
    own = own_dsn and domain_conn is not None
    if own:
        db = domain_conn
        lock = db_registry.domain_lock("runtime")
        table = "agent_tasks"
    else:
        if own_dsn:
            log.warning(
                f"release guard: runtime domain dsn configured but "
                f"domain_db() unavailable, fall back to process db "
                f"(session_key={session_key})"
            )
        db = domain_conn or sm.db
        db_registry.warn_if_cross_domain_fallback("runtime")
        lock = sm.db_lock
        table = t_runtime("agent_tasks")
    with lock:
        return fn(db, table), ("runtime" if own else "process")


def _read_task_query(session_key: str, sql_for: Callable[[str], str]):

    def _query(conn, table=None):
        source = "agent_tasks" if table is None else table
        return _fetch_one(conn, sql_for(source), (session_key,))

    try:
        result, _backend = _runtime_read(session_key, _query)
    except Exception as e:
        _record_fail_open(session_key, e, _probe_mysql_backend())
        return None
    return result


def _read_task_issue_id(session_key: str) -> str | None:
    row = _read_task_query(
        session_key, lambda source: f"SELECT issue_id FROM {source} WHERE id=?")
    return None if not row else str(row[0] or "")


def _read_task_context_row(session_key: str):
    return _read_task_query(
        session_key,
        lambda source: f"SELECT issue_id, env_extra FROM {source} WHERE id=?")


def _task_issue_from_raw(raw, session_key: str, repo_key: str) -> int | None:
    raw = str(raw or "").strip()
    if not raw or raw.startswith("autopilot-") or "pr_" in raw:
        return None
    from src.kernel.issue_ident import normalize_issue_ident

    norm = normalize_issue_ident(raw)
    if not norm:
        log.warning(
            f"release guard: invalid task issue ident fail-fast "
            f"reason=invalid_task_issue session_key={session_key or '-'} "
            f"target_ident={raw}"
        )
        return None
    if not norm.isdigit():
        return None
    issue_id = int(norm)
    if issue_id <= 0:
        return None
    exists = _task_issue_card_exists(session_key, repo_key, issue_id)
    if exists is False:
        log.warning(
            f"release guard: task issue not found in local cards, keep asserting "
            f"reason=invalid_task_issue session_key={session_key or '-'} "
            f"target_ident={norm} repo_key={repo_key or '-'}"
        )
        return issue_id
    if exists is None:
        _record_fail_open(session_key, "card probe unreachable", None)
    return issue_id


def _injected_issue_pr(env_raw, session_key: str) -> tuple[int | None, int | None]:
    if not env_raw:
        return None, None
    try:
        from src.domains.runtime.engine.env_extra_security import (
            decrypt_env_extra_with_status,
        )
        env, _status = decrypt_env_extra_with_status(
            env_raw, task_id=session_key, plaintext_policy="report")
    except Exception as e:
        log.warning(f"release guard: task env decrypt skipped "
                    f"session_key={session_key or '-'}: {e}")
        return None, None
    if not isinstance(env, dict):
        return None, None
    return (_positive_int(env.get("ISSUE_NUMBER")),
            _positive_int(env.get("PR_NUMBER")))


def _positive_int(value) -> int | None:
    number = _as_int(value)
    return number if number and number > 0 else None


_PR_SUB_TASK_RE = re.compile(r"^#?pr_(\d+)(?:_[A-Za-z0-9._-]+)?$")


def _task_pr_from_issue_id(raw) -> int | None:
    match = _PR_SUB_TASK_RE.fullmatch(str(raw or "").strip())
    return _positive_int(match.group(1)) if match else None


def resolve_session_write_context(user: dict, *, provider: str, repo_key: str,
                                  pr_number) -> dict:
    context = {
        "task_issue": None,
        "task_pr": None,
        "injected_issue": None,
        "injected_pr": None,
        "session_pr_write": False,
    }
    session_key = str((user or {}).get("session_key") or "").strip()
    if (user and session_key and is_worker_session(user)
            and (user.get("agent_type") or "") != "chat"):
        row = _read_task_context_row(session_key)
        if row:
            context["task_issue"] = _task_issue_from_raw(
                row[0], session_key, str(user.get("repo_key") or ""))
            context["task_pr"] = _task_pr_from_issue_id(row[0])
            context["injected_issue"], context["injected_pr"] = _injected_issue_pr(
                row[1], session_key)
        from src.kernel.outbound_ledger import session_touched_pr
        context["session_pr_write"] = bool(
            session_touched_pr(provider, repo_key, session_key, str(pr_number)))
    field_hits = {
        "task_binding": bool(context["task_issue"]),
        "task_pr_binding": bool(context["task_pr"]),
        "session_issue_number": bool(context["injected_issue"]),
        "session_pr_number": bool(context["injected_pr"]),
        "session_pr_write": bool(context["session_pr_write"]),
    }
    context["recognized"] = [name for name, hit in field_hits.items() if hit]
    context["unrecognized"] = [name for name, hit in field_hits.items() if not hit]
    return context


def _task_issue_card_exists(session_key: str, repo_key: str, issue_id: int) -> bool | None:
    rk = str(repo_key or "").strip()

    def _card_query(conn, table=None):
        nonlocal rk
        probe_rk = rk
        if not probe_rk:
            agent_table = "agent_tasks" if table is None else (table or "agent_tasks")
            row = _fetch_one(
                conn, f"SELECT repo_key FROM {agent_table} WHERE id=?", (session_key,))
            probe_rk = str((row[0] if row else "") or "").strip()
        if not probe_rk:
            return None
        return bool(_fetch_one(
            conn, "SELECT 1 FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
            (probe_rk, issue_id)))

    def _card_fallback(conn, table=None):
        agent_table = table or "agent_tasks"
        prefix = agent_table[: -len("agent_tasks")] if agent_table.endswith("agent_tasks") else ""
        row = _fetch_one(
            conn, f"SELECT repo_key FROM {agent_table} WHERE id=?", (session_key,))
        probe_rk = str((row[0] if row else "") or "").strip()
        if not probe_rk:
            return None
        return bool(_fetch_one(
            conn, f"SELECT 1 FROM {prefix}issue WHERE repo_key=? AND issue_number=? LIMIT 1",
            (probe_rk, issue_id)))

    try:
        from src.kernel import db_registry
        uses_fallback_prefix = False
        try:
            own_dsn = db_registry.uses_own_dsn("runtime")
            uses_fallback_prefix = bool(own_dsn) and db_registry.domain_db("runtime") is None
        except Exception:
            uses_fallback_prefix = False
        query_fn = _card_fallback if uses_fallback_prefix else _card_query
        result, backend = _runtime_read(session_key, query_fn)
        _LAST_PROBE_BACKEND = backend
        return result
    except Exception as e:
        _record_fail_open(session_key, e, _probe_mysql_backend())
        log.warning(f"release guard: task issue existence probe skipped "
                    f"({session_key}): {e}")
        return None


def resolve_session_task_issue(user: dict) -> int | None:
    if not user or not is_worker_session(user):
        return None
    if (user.get("agent_type") or "") == "chat":
        return None
    session_key = str(user.get("session_key") or "").strip()
    if not session_key:
        return None
    return _task_issue_from_raw(
        _read_task_issue_id(session_key), session_key,
        str(user.get("repo_key") or ""))


_AUDIT_TABLE = "grape_t_release_guard_cross_issue_audit"


def _audit_db_target():
    from src.kernel import db_registry
    from src.kernel import session_manager as sm
    from src.kernel.db import t_runtime

    domain_conn = None
    own_dsn = False
    try:
        domain_conn = db_registry.domain_db("runtime")
        own_dsn = db_registry.uses_own_dsn("runtime")
    except Exception as e:
        log.warning(f"release guard audit: runtime domain route probe failed: {e}")
    if own_dsn and domain_conn is not None:
        return domain_conn, db_registry.domain_lock("runtime"), _AUDIT_TABLE
    if own_dsn:
        log.warning("release guard audit: runtime domain dsn configured but "
                    "domain_db() unavailable, fall back to process db")
    return sm.db, sm.db_lock, t_runtime(_AUDIT_TABLE)


def _is_missing_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    if ("unknown column" in msg or "no such column" in msg
            or "has no column named" in msg):
        return True
    args = getattr(exc, "args", ())
    if args:
        try:
            return int(args[0]) == 1054
        except (TypeError, ValueError):
            return False
    return False


def _audit_cross_issue(*, session_key: str, task_issue: int, target_issue: int,
                       operation: str, repo_key: str,
                       source_repo_key: str = "", target_repo_key: str = "") -> bool:
    log.info(
        f"release guard cross-issue allow session_key={session_key or '-'} "
        f"task=#{task_issue} target=#{target_issue} "
        f"operation={operation} repo_key={repo_key or '-'} "
        f"source_repo_key={source_repo_key or '-'} target_repo_key={target_repo_key or '-'}")
    try:
        db, lock, table = _audit_db_target()
        _created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _row = (uuid.uuid4().hex, str(session_key or ""), str(task_issue),
                str(target_issue), str(operation or ""), str(repo_key or ""),
                str(source_repo_key or ""), str(target_repo_key or ""), _created)
        with lock:
            cur = db.cursor()
            try:
                try:
                    cur.execute(
                        f"INSERT INTO {table} (id, session_key, task_issue, target_issue, "
                        f"operation, repo_key, source_repo_key, target_repo_key, created_at) "
                        f"VALUES (?,?,?,?,?,?,?,?,?)", _row)
                except Exception as _ce:
                    if not _is_missing_column(_ce):
                        raise
                    log.warning(
                        f"release guard cross-issue audit: new columns unavailable "
                        f"({_ce}); falling back to legacy columns")
                    try:
                        db.rollback()
                    except Exception as _re:
                        log.debug(f"release guard audit: rollback before legacy insert "
                                  f"failed: {_re}")
                    legacy = db.cursor()
                    try:
                        legacy.execute(
                            f"INSERT INTO {table} (id, session_key, task_issue, target_issue, "
                            f"operation, repo_key, created_at) VALUES (?,?,?,?,?,?,?)",
                            _row[:6] + (_created,))
                    finally:
                        try:
                            legacy.close()
                        except Exception as _xe:
                            log.debug(f"release guard audit: close legacy cursor failed: {_xe}")
            finally:
                try:
                    cur.close()
                except Exception as _xe:
                    log.debug(f"release guard audit: close cursor failed: {_xe}")
            db.commit()
        return True
    except Exception as e:
        log.warning(
            f"release guard cross-issue audit write failed "
            f"(task=#{task_issue} target=#{target_issue} operation={operation}): {e}")
        return False


def authorize_cross_issue(*, task_issue, target_issue, scope_ok=None, issue_exists=None,
                          session_key: str = "", repo_key: str = "",
                          operation: str = "write", cross_repo: dict | None = None,
                          source_repo_key: str = "", target_repo_key: str = "",
                          audit_sink: list | None = None) -> tuple[bool, str, str]:
    expected = _as_int(task_issue)
    if expected is None or expected <= 0:
        return True, "", ""
    target = _as_int(target_issue)
    _cross = bool(cross_repo and cross_repo.get("granted"))
    if not _cross and (target is None or target == expected):
        return True, "", ""

    if scope_ok is False and not _cross:
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，且当前 token 的会话作用域不属于本仓库，"
            f"已拒绝跨单写入（allow_cross_issue 只对本仓会话生效；跨仓归并/转交请走"
            f"受控入口 cross_link=true 或 source_repo+source_issue）"), REASON_CROSS_REPO
    if _cross and not (source_repo_key or (cross_repo or {}).get("source_repo_key")):
        return False, (
            f"发布前一致性断言失败：{operation} 跨仓写入目标 Issue #{target} 缺少可核验的"
            f"来源仓身份（会话 token 的仓库作用域不可用），已按 fail-closed 中止"
            f"（未写入线上）"), REASON_CROSS_REPO
    if target is None:
        return False, (
            f"发布前一致性断言失败：{operation} 跨仓写入缺少目标 Issue 号，"
            f"已中止（未写入线上）"), REASON_CROSS_REPO
    if issue_exists is None:
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致；跨单放行需要核验目标 Issue 存在性，"
            f"但当前请求未提供探测通道，已按 fail-closed 中止（未写入线上）"), REASON_TARGET
    try:
        exists = bool(issue_exists(target))
    except Exception as e:
        log.warning(f"release guard cross-issue probe failed "
                    f"(operation={operation} target=#{target} task=#{expected}): {e}")
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，且探测目标 Issue 是否存在时失败"
            f"（{str(e)[:120]}），已按 fail-closed 中止（未写入线上）"), REASON_TARGET
    if not exists:
        _where = "目标仓" if _cross else "本仓"
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 在{_where}不存在，"
            f"跨单放行被拒绝（allow_cross_issue 只允许写入已存在的 Issue）"), REASON_TARGET

    _recorded = _audit_cross_issue(
        session_key=session_key, task_issue=expected, target_issue=target,
        operation=operation, repo_key=repo_key,
        source_repo_key=source_repo_key or (cross_repo or {}).get("source_repo_key", ""),
        target_repo_key=target_repo_key or (cross_repo or {}).get("target_repo_key", ""))
    if audit_sink is not None:
        audit_sink.append({"target_issue": target, "recorded": bool(_recorded)})
    return True, "", ""


def chain_authorized(*, session_key: str = "", task_issue=None, target_issue=None,
                     repo_key: str = "") -> bool:
    _task = _as_int(task_issue)
    _target = _as_int(target_issue)
    if not session_key or _task is None or _target is None or _task == _target:
        return False
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT issue_session_id FROM agent_tasks WHERE id=?", (session_key,)
            ).fetchone()
            _chain = str((row[0] if row else "") or "").strip()
            if not _chain:
                return False
            _repo = str(repo_key or "").strip()
            if not _repo:
                cur_repo = c.execute(
                    "SELECT repo_key FROM agent_tasks WHERE id=?", (session_key,)
                ).fetchone()
                _repo = str((cur_repo[0] if cur_repo else "") or "").strip()
            if not _repo:
                return False
            hit = c.execute(
                "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id IN (?,?) "
                "AND issue_session_id=? LIMIT 1",
                (_repo, str(_target), f"#{_target}", _chain),
            ).fetchone()
            return bool(hit)
    except Exception as e:
        log.warning(f"release guard chain authorization probe failed "
                    f"(session={session_key} target=#{_target}): {e}")
        return False


def check_issue_consistency(*, task_issue, target_issue=None, title: str = "", body: str = "",
                            related_issue_nums=None, allow_cross_issue: bool = False,
                            operation: str = "write", with_reason: bool = False) -> tuple:
    def _out(ok: bool, message: str = "", reason: str = ""):
        return (ok, message, reason) if with_reason else (ok, message)

    expected = _as_int(task_issue)
    if expected is None or expected <= 0:
        return _out(True)
    if allow_cross_issue:
        return _out(True)

    target = _as_int(target_issue)

    if target is not None and (body or "").strip() and target != expected:
        return _out(False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，已中止且未写入线上（目标 Issue 与当前任务不是同一个；"
            f"如为跨单协同请显式传 allow_cross_issue=true）"), REASON_TARGET)

    if (title or "").strip():
        hit = _first_issue_ref_match(title)
        if hit is not None and hit[0] != expected:
            ref, token = hit
            return _out(False, (
                f"发布前一致性断言失败：{operation} 标题中的 Issue 引用 #{ref} 与当前任务 "
                f"Issue #{expected} 不一致（命中 token: `{token}`；命中原因=标题主语不一致）。"
                f"若标题确为当前任务内容，则疑似暂存标题被其他会话覆写；"
                f"已中止且未写入线上，如为跨单协同请显式传 allow_cross_issue=true"), REASON_TITLE)

    if (body or "").strip():
        hit = _first_issue_anchor_match(body)
        if hit is not None and hit[0] != expected:
            anchor, token = hit
            return _out(False, (
                f"发布前一致性断言失败：{operation} 正文主语为 Issue #{anchor}，与当前任务 "
                f"Issue #{expected} 不一致（命中 token: `{token}`；命中原因=正文主语不一致）。"
                f"若正文确为当前任务内容，则疑似暂存文件被其他会话覆写；"
                f"已中止且未写入线上，如为跨单引用请改写主语或显式传 allow_cross_issue=true"),
                REASON_ANCHOR)

    if related_issue_nums:
        nums = [n for n in (_as_int(x) for x in related_issue_nums) if n is not None]
        if nums and expected not in nums:
            return _out(False, (
                f"发布前一致性断言失败：{operation} 关联 Issue {nums} 未包含当前任务 "
                f"Issue #{expected}，已中止且未写入线上（疑似关联列表来自其他会话，"
                f"如为跨单协同请显式传 allow_cross_issue=true）"), REASON_RELATED)

    return _out(True)
