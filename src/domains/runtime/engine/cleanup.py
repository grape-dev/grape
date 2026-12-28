import asyncio, contextlib, fnmatch, json, math, os, re, shutil, tempfile, time

from src.kernel import config, db_registry
from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.config import log, CHAT_CWD_BASE

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import repogit
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES

_SWEEP_INTERVAL = int(os.environ.get("SWEEPER_INTERVAL_SECONDS", "900"))

_ZOMBIE_TTL_DAYS = int(os.environ.get("SWEEPER_ZOMBIE_TTL_DAYS", "3"))

_SESSION_DIR_TTL_DAYS = int(os.environ.get("SWEEPER_SESSION_DIR_TTL_DAYS", "3"))

_QUEUED_STALE_MINUTES = int(os.environ.get("SWEEPER_QUEUED_STALE_MINUTES", "180"))
_TASK_TMPDIR_TTL_SECONDS = int(os.environ.get("SWEEPER_TASK_TMPDIR_TTL_SECONDS", "7200"))
_OPCODE_FLAT_RESIDUAL_NAMES = frozenset({
    "body.md", "req.json", "spec.md",
})
_SESSION_DIR_MARKER = ".grape-session-tmpdir"


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        log.warning(f"sweeper: invalid {name}={raw!r}, falling back to {default}")
        return default
    if value < minimum:
        log.warning(f"sweeper: {name}={raw!r} below minimum {minimum}, "
                    f"falling back to {default}")
        return default
    return value


def _env_int_opt(name: str) -> int | None:
    """Env int with no hardcoded default — None when env unset."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


_TMP_JANITOR_MODES = ("on", "dry", "off")


def _tmp_janitor_mode() -> str:
    raw = (os.environ.get("SWEEPER_TMP_JANITOR") or "on").strip().lower()
    if raw in _TMP_JANITOR_MODES:
        return raw
    log.warning(f"sweeper: unknown SWEEPER_TMP_JANITOR={raw!r}, "
                f"falling back to dry (统计但不删除)")
    return "dry"


_TMP_JANITOR_DEFAULT_PATTERNS = (
    "qa[0-9]*,qa-*,pr[0-9]*,pr-*,verify[0-9]*,verify-*,base[0-9]*,rev[0-9]*,"
    "head[0-9]*,deploy-ws,venv[0-9]*,venv-*,pkg-*,wt-*"
)
_TMP_JANITOR_MIN_LITERAL_PREFIX = 2


def _sanitize_tmp_patterns(raw) -> tuple:
    kept = []
    for item in raw or ():
        _pat = str(item or "").strip()
        if not _pat:
            continue
        if _pat[0] in "*?[":
            log.warning(f"sweeper: reject SWEEPER_TMP_PATTERNS={_pat!r} "
                        f"(no literal prefix, too broad)")
            continue
        _prefix = re.match(r"[0-9A-Za-z_.\-]+", _pat)
        if not _prefix or len(_prefix.group(0)) < _TMP_JANITOR_MIN_LITERAL_PREFIX:
            log.warning(f"sweeper: reject SWEEPER_TMP_PATTERNS={_pat!r} "
                        f"(literal prefix shorter than "
                        f"{_TMP_JANITOR_MIN_LITERAL_PREFIX})")
            continue
        kept.append(_pat)
    if not kept:
        log.warning("sweeper: all SWEEPER_TMP_PATTERNS rejected, "
                    "falling back to the default whitelist")
        return tuple(p.strip() for p in _TMP_JANITOR_DEFAULT_PATTERNS.split(",")
                     if p.strip())
    return tuple(kept)


_TMP_JANITOR_MODE = _tmp_janitor_mode()
_TMP_JANITOR_TTL_SECONDS = _env_int("SWEEPER_TMP_TTL_SECONDS", 7200)
_TMP_JANITOR_PATTERNS = _sanitize_tmp_patterns(
    (os.environ.get(
        "SWEEPER_TMP_PATTERNS",
        _TMP_JANITOR_DEFAULT_PATTERNS,
    ) or "").split(","))
_TMP_JANITOR_MAX_ITEMS = _env_int("SWEEPER_TMP_MAX_ITEMS", 2000)
# Issue #7580：占用判定（子项 mtime 扫描）的单目录条目上限。扫描覆盖全部条目且均
# 过期才能判定非占用；未穷尽扫描时保守保留，直到根目录年龄超过兜底 TTL 才回收，
# 避免超大残留目录把单轮 sweeper 拖住又被永久保留；env 可调。
# ── B2 C5-2: two sweeper constants — purely env-driven, NO hardcoded defaults (Issue #7537) ──
# Override via SWEEPER_TMP_IN_USE_SCAN_LIMIT / SWEEPER_TMP_IN_USE_FALLBACK_TTL_SECONDS.
# When env is unset the constant is None: scan limit None → exhaustive scan;
# fallback TTL None → conservatively treat dir as in-use (safe).
# This is NOT fail-open: the operator intentionally left these unconfigured;
# production deployments MUST set both env variables
# (see docs/issue-7520/pending-values.md).
#
# Five-source rationale (per B2 Gate 6):
#   1. POSIX/标准: no standard defines tmp dir scan limits or reclaim TTL
#   2. 仓内计数: no existing /tmp directory entry count distribution measurement
#   3. 业务: Issue #7580 requires conservative reclaim to avoid killing active tasks
#   4. 类比: OS getdents64 batch ~2048 entries; max task runtime ~2h → 7d TTL is ~84x headroom
# 5. 实测: INSUFFICIENT DATA — no线上任务 /tmp 目录条目数分布与最长执行时长测量
# No hardcoded default: operator tunes per environment after deployment measurement.
_TMP_IN_USE_SCAN_LIMIT = _env_int_opt("SWEEPER_TMP_IN_USE_SCAN_LIMIT")  # None = no limit
_TMP_IN_USE_FALLBACK_TTL_SECONDS = _env_int_opt("SWEEPER_TMP_IN_USE_FALLBACK_TTL_SECONDS")  # None = conservative

_tmp_janitor_items_total = 0
_tmp_janitor_bytes_total = 0

_DEAD_RUNTIME_MINUTES = int(os.environ.get("SWEEPER_DEAD_RUNTIME_MINUTES", "30"))
_RUNNING_IDLE_MINUTES = int(os.environ.get("SWEEPER_RUNNING_IDLE_MINUTES", "120"))

def _sweep_base_branch(repo_key: str) -> str:
    _wb = (os.environ.get("GRAPE_WORK_BRANCH") or "").strip()
    if _wb:
        return _wb
    try:
        return repogit._read_scene_work_branch(repo_key) or ""
    except Exception:
        return ""

def _long_running_minutes() -> int:
    _env = os.environ.get("SWEEPER_LONG_RUNNING_MINUTES", "").strip()
    if _env:
        try:
            v = int(float(_env))
            if v > 0:
                return v
        except Exception as e:
            log.debug(f"sweeper: SWEEPER_LONG_RUNNING_MINUTES={_env!r} invalid, fallback default: {e}")
    from src.kernel.config import get_orphan_threshold_minutes
    return get_orphan_threshold_minutes()

_QUEUED_STALE_TXT = "中断：queued 超时无 worker 认领（sweeper 兜底回收）"

def _dead_runtime_reason(runtime_id, last_seen, last_seen_age_min: float,
                         threshold_min: int) -> str:
    return (f"中断：running/dispatched 悬空，所属 runtime #{runtime_id} 二次复核仍为 offline；"
            f"最后心跳 {last_seen or '未知'}（距今 {last_seen_age_min:.0f} 分钟，"
            f"阈值 {threshold_min} 分钟），判定依据：重启护栏外 + 二次心跳证据确认离线"
            f"（sweeper 兜底回收）")


_LONG_RUNNING_TXT = "中断：running/dispatched 超长未收敛（sweeper 兜底回收，worker 任务超时阈值 1h）"
_IDLE_RUNNING_TXT = ("中断：running 任务长时间无执行消息（complete/fail 回报丢失，"
                     "sweeper 兜底回收并归还并发槽）")

_DUAL_SIGNAL_TXT = "中断：双信号已齐（stream_ended+self_reported）但终态未收敛（sweeper 兜底回收）"

_NO_TASK_TXT = "中断：running 超时无任务执行记录，且 agent_tasks 无任何关联行——疑似创建任务失败（create_direct_task/enqueue 未落行，请查服务端日志）"
_TIMEOUT_TXT = "中断：running 超时无活跃任务执行记录（sweeper 兜底回收）"

_TIMELINE_EVENT_TYPES = SYSTEM_TRACE_EVENT_TYPES
_TIMELINE_REF_TXT = ("时间线留痕（非执行事件）：关联任务 {tid} 终态 {st}；"
                     "本行只记录重派/停摆/阻塞/处置诊断，执行结果看该任务与原事件。")

from src.domains.runtime.engine.liveness import (
    PENDING_STREAM_ACTIVE_WINDOW_SECONDS as _PENDING_STREAM_ACTIVE_WINDOW_SECONDS,
)

_PROBE_BATCH = 200

_PROCESS_STARTED_AT = time.time()


def _restart_grace_minutes() -> float:
    _env = (os.environ.get("SWEEPER_RESTART_GRACE_MINUTES") or "").strip()
    if _env:
        try:
            return float(_env)
        except ValueError as _e:
            log.debug(f"sweeper: invalid SWEEPER_RESTART_GRACE_MINUTES={_env!r}, "
                      f"fallback to default 10min: {_e}")
    return 10.0

_DUAL_SIGNAL_OK_TXT = "已完成：agent 自报成功（stream_ended+self_reported，sweeper 补偿收敛）"

_GIT_AGENTS = tuple(role_to_legacy(r) for r in ROLES)

from src.kernel.task_states import TERMINAL_TASK_STATUSES


def _non_terminal_status_sql(column: str = "t.status") -> tuple[str, tuple]:
    marks = ",".join("?" * len(TERMINAL_TASK_STATUSES))
    sql = (f"(COALESCE(TRIM({column}), '')='' "
           f"OR TRIM({column}) NOT IN ({marks}))")
    return sql, tuple(TERMINAL_TASK_STATUSES)


_SWEEPER_LOCK_MODE = (os.environ.get("SWEEPER_LOCK_MODE", "legacy") or "legacy").strip().lower()


_OWN_MODE_LOGGED = False


def _use_own_sweeper_conn() -> bool:
    global _OWN_MODE_LOGGED
    if _SWEEPER_LOCK_MODE not in ("own", "1", "true", "yes"):
        return False
    try:
        ok = bool(db_registry.uses_own_dsn("runtime"))
    except Exception:
        return False
    if ok and not _OWN_MODE_LOGGED:
        _OWN_MODE_LOGGED = True
        log.info("sweeper: SWEEPER_LOCK_MODE=own —— 使用 runtime 域独立连接，不占用进程 db_lock")
    return ok


def _log_round(scope: str, cleaned: int, elapsed: float) -> None:
    if elapsed >= 2.0:
        log.warning(f"sweeper round '{scope}' took {elapsed:.1f}s, cleaned={cleaned}")
    else:
        log.info(f"sweeper round '{scope}' done in {elapsed:.2f}s, cleaned={cleaned}")


def _commit() -> None:
    if _use_own_sweeper_conn():
        return
    try:
        with db_lock:
            db.commit()
    except Exception as e:
        log.debug(f"sweeper commit failed: {e}")


class _ReplicaLock:

    def __init__(self, key: str):
        self.key = key
        self._conn = None
        self._held = False

    def acquire(self) -> bool:
        if not _use_own_sweeper_conn():
            return True
        conn = None
        try:
            conn = db_registry.new_connection("runtime", autocommit=True, pooled=False)
            cur = conn.cursor()
            cur.execute("SELECT GET_LOCK(?, 0)", (self.key,))
            row = cur.fetchone()
            if row and row[0] == 1:
                self._conn, self._held = conn, True
                return True
            try:
                conn.close()
            except Exception:
                log.debug("sweeper: 关闭独立连接失败（忽略）")
            return False
        except Exception as e:
            log.debug(f"sweeper lock unavailable ({self.key}): {e}")
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("sweeper: 关闭独立连接失败（忽略）")
            return True

    def release(self) -> None:
        if self._conn is None:
            return
        try:
            if self._held:
                self._conn.cursor().execute("SELECT RELEASE_LOCK(?)", (self.key,))
        except Exception as e:
            log.debug(f"sweeper release failed ({self.key}): {e}")
        finally:
            try:
                self._conn.close()
            except Exception:
                log.debug("sweeper: 关闭独立连接失败（忽略）")
            self._conn, self._held = None, False


def replica_lock(key: str) -> _ReplicaLock:
    return _ReplicaLock(key)


_CHAT_STATUS_IDX_READY = False


def _ensure_chat_status_index(conn) -> None:
    global _CHAT_STATUS_IDX_READY
    if _CHAT_STATUS_IDX_READY:
        return
    _CHAT_STATUS_IDX_READY = True
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name='chat_conversations' "
            "AND index_name='idx_chat_conv_status'")
        row = cur.fetchone()
        if row and row[0]:
            return
        cur.execute("CREATE INDEX idx_chat_conv_status ON chat_conversations(status(191))")
        log.info("sweeper: created index idx_chat_conv_status on chat_conversations(status)")
    except Exception as e:
        log.debug(f"sweeper: chat_conversations(status) index ensure skipped: {e}")


@contextlib.contextmanager
def _sweep_mgmt_cursor():
    if _use_own_sweeper_conn() and db_registry.uses_own_dsn("mgmt"):
        conn = db_registry.new_connection("mgmt", autocommit=True)
        try:
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"sweeper mgmt 连接关闭失败: {_ce}")
        return
    with db_lock:
        yield db.cursor()


@contextlib.contextmanager
def _sweep_cursor():
    if db_registry.uses_own_dsn("runtime"):
        conn = db_registry.new_connection("runtime", autocommit=True)
        try:
            _ensure_chat_status_index(conn)
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"sweeper 独立连接关闭失败: {_ce}")
        return
    with db_lock:
        yield db.cursor()

def _second_sweep_cursor(c):
    if isinstance(c, db_registry._CompatCursor):
        return db_registry._CompatCursor(c.connection.cursor())
    return db.cursor()

def _done_issues() -> list[tuple[str, str]]:
    with _sweep_cursor() as c:
        rows = c.execute("SELECT repo_key, issue_number FROM issue WHERE stage='done'").fetchall()
        return [(r[0], f"#{r[1]}") for r in rows]

def _issue_pr_numbers(repo_key: str, issue_num) -> list[str]:
    from src.domains.runtime.engine import repogit
    from src.kernel.pr_scope import normalize_pr_number
    issue_root = os.path.dirname(repogit.issue_dir_for(repo_key, "coding", issue_num))
    try:
        names = os.listdir(issue_root)
    except Exception:
        return []
    out = []
    for name in names:
        if not name.startswith("pr-"):
            continue
        _pr = normalize_pr_number(name[3:])
        if _pr:
            out.append(_pr)
    return out


def _query_active_issue_sessions(where: str = "", params: tuple = ()) -> list:
    with _sweep_cursor() as c:
        status_sql, status_params = _non_terminal_status_sql("t.status")
        c.execute(
            "SELECT DISTINCT t.id, s.repo_key, s.agent_type, s.issue_id "
            "FROM agent_tasks t JOIN issue_agent_session s "
            "ON s.id=t.issue_session_id "
            f"WHERE {status_sql} "
            "AND t.issue_session_id!=''" + (where or ""),
            status_params + tuple(params or ()))
        return c.fetchall()


def _active_issue_sessions_full() -> set[tuple[str, str, str, str]]:
    from src.api.session_store import split_issue_session_key
    from src.kernel.pr_scope import normalize_pr_number
    active = set()
    for _tid, rk, ag, iid in _query_active_issue_sessions():
        _issue_id, _pr = split_issue_session_key(iid or "")
        active.add((rk, ag, str(_issue_id).lstrip("#"),
                    normalize_pr_number(_pr)))
    return active


def _active_task_workdirs(exclude_task_id: str = "") -> set[str]:
    tid = str(exclude_task_id or "").strip()
    status_sql, status_params = _non_terminal_status_sql("status")
    sql = "SELECT cwd FROM agent_tasks WHERE " + status_sql
    params = list(status_params)
    if tid:
        sql += " AND id!=? AND status IN ('dispatched','running')"
        params.append(tid)
    try:
        with _sweep_cursor() as c:
            rows = c.execute(sql, tuple(params)).fetchall()
    except Exception as e:
        log.warning(f"sweeper active task workdir probe failed: {e}")
        return set()
    out = set()
    for row in rows:
        cwd = str(row[0] or "").strip()
        if cwd:
            out.add(os.path.realpath(cwd))
    return out


def _active_issue_sessions() -> set[tuple[str, str, str]]:
    return {(rk, ag, issue) for rk, ag, issue, _pr in _active_issue_sessions_full()}

def _active_issue_sibling_tasks(repo_key: str, agent_type: str, issue_num,
                                task_id: str, pr_number="") -> set | None:
    tid = str(task_id or "")
    if not tid:
        return None
    from src.api.session_store import split_issue_session_key
    from src.kernel.pr_scope import normalize_pr_number
    try:
        rows = _query_active_issue_sessions(
            " AND t.id!=? AND s.repo_key=? AND s.agent_type=? "
            "AND t.status IN ('dispatched','running')",
            (tid, str(repo_key or ""), str(agent_type or "")))
    except Exception as e:
        log.debug(f"active issue sibling probe skipped: {e}")
        return None
    want_issue = str(issue_num or "").lstrip("#")
    want_pr = normalize_pr_number(pr_number)
    out = set()
    for row in rows:
        rid, _rk, _ag, iid = row[0], row[1], row[2], row[3]
        _issue_id, _pr = split_issue_session_key(iid or "")
        if (str(_issue_id).lstrip("#") == want_issue
                and normalize_pr_number(_pr) == want_pr):
            out.add(str(rid))
    return out


_MATERIALIZED_WORKDIR_SUBDIRS = (
    ".skills", ".project-info", ".knowledge", ".org-context", "attachments",
)


def _paths_overlap(one: str, two: str) -> bool:
    a = os.path.realpath(one).rstrip(os.sep)
    b = os.path.realpath(two).rstrip(os.sep)
    if not a or not b:
        return False
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def workdir_has_active_task(path: str, exclude_task_id: str = "") -> bool:
    """该目录是否仍被未终态任务引用（任务 cwd 与目录相等或互为子目录）。

    探测失败 fail-closed 返回 True：不确定是否仍有任务引用时保留目录，
    避免任务执行中途 ``.skills`` 被清理。``exclude_task_id`` 用于任务自身终态
    清理排除自己（调用清理时自身状态可能尚未落终态）。
    """
    if not path:
        return False
    ok, cwds = _query_active_task_cwds(exclude_task_id)
    if not ok:
        return True
    return any(_paths_overlap(path, cwd) for cwd in cwds)


def drop_task_materialized_dirs(cwd: str, exclude_task_id: str = "") -> bool:
    """清理工位物化目录；仍被活跃任务引用或探测失败时返回 True 表示保留现场。"""
    if not cwd or not os.path.isdir(cwd):
        return False
    try:
        if workdir_has_active_task(cwd, exclude_task_id=exclude_task_id or ""):
            log.info(f"workspace materialized dirs kept: active task reference "
                     f"path={cwd}")
            return True
    except Exception as e:
        log.warning(f"workspace materialized dirs kept: active task probe error "
                    f"path={cwd}: {e}")
        return True
    for sub in _MATERIALIZED_WORKDIR_SUBDIRS:
        p = os.path.join(cwd, sub)
        try:
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        except Exception as e:
            log.warning(f"workspace materialized dir cleanup failed path={p}: {e}")
    return False


def _resolve_repo_git_token(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token or ""
    except Exception as e:
        log.warning(f"sweeper git token resolve failed {repo_key}: {e}")
        return ""


def _clear_deferred_reset_for_removed_workdir(path: str) -> None:
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_for_workdir,
        )
        clear_deferred_reset_for_workdir(path)
    except Exception as e:
        log.debug(f"sweeper deferred reset record clear skipped {path}: {e}")


def _zombie_issue_dirs(ttl: float) -> list[str]:
    out = []
    now = time.time()
    try:
        _active = _active_issue_sessions()
    except Exception as _ae:
        log.debug(f"sweeper zombie active-session probe skipped: {_ae}")
        _active = None
    _task_dirs = _active_task_workdirs()
    from src.domains.runtime.engine import repogit as _rg

    def _in_flight(p: str) -> bool:
        try:
            from src.domains.runtime.engine.worktree_guard import parse_issue_workdir
            rk, num, ag = parse_issue_workdir(p)
            return _rg.workspace_in_flight(p, rk, num, ag, active=_active,
                                           active_workdirs=_task_dirs)
        except Exception:
            return True

    def _check(p: str):
        if not os.path.isdir(p):
            return
        if _in_flight(p):
            return
        try:
            mtime = os.path.getmtime(p)
        except Exception:
            return
        if now - mtime > ttl:
            out.append(p)

    def _scan_repo_dir(repo_dir: str):
        if not os.path.isdir(repo_dir):
            return
        issues_root = os.path.join(repo_dir, "issues")
        if os.path.isdir(issues_root):
            for num in os.listdir(issues_root):
                issue_dir = os.path.join(issues_root, num)
                if not os.path.isdir(issue_dir):
                    continue
                for agent in _GIT_AGENTS:
                    _check(os.path.join(issue_dir, agent))
                for sub in os.listdir(issue_dir):
                    if not sub.startswith("pr-"):
                        continue
                    pr_dir = os.path.join(issue_dir, sub)
                    if not os.path.isdir(pr_dir):
                        continue
                    for agent in _GIT_AGENTS:
                        _check(os.path.join(pr_dir, agent))
        prs_root = os.path.join(repo_dir, "prs")
        if os.path.isdir(prs_root):
            for pr in os.listdir(prs_root):
                pr_dir = os.path.join(prs_root, pr)
                if not os.path.isdir(pr_dir):
                    continue
                for agent in _GIT_AGENTS:
                    _check(os.path.join(pr_dir, agent))
        for agent in _GIT_AGENTS:
            issues = os.path.join(repo_dir, agent, "issues")
            if not os.path.isdir(issues):
                continue
            for num in os.listdir(issues):
                _check(os.path.join(issues, num))

    try:
        _ws = config.WORKSPACE_DIR
        if not os.path.isdir(_ws):
            return out
        for entry1 in os.listdir(_ws):
            d1 = os.path.join(_ws, entry1)
            if not os.path.isdir(d1):
                continue
            for entry2 in os.listdir(d1):
                d2 = os.path.join(d1, entry2)
                if not os.path.isdir(d2):
                    continue
                if (os.path.isdir(os.path.join(d2, "issues"))
                        or os.path.isdir(os.path.join(d2, "prs"))):
                    _scan_repo_dir(d2)
                for entry3 in os.listdir(d2):
                    d3 = os.path.join(d2, entry3)
                    if os.path.isdir(d3) and (
                            os.path.isdir(os.path.join(d3, "issues"))
                            or os.path.isdir(os.path.join(d3, "prs"))):
                        _scan_repo_dir(d3)
    except Exception as e:
        log.warning(f"sweeper zombie scan failed: {e}")
    return out

def _active_chat_conv_ids() -> set[str]:
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id FROM chat_conversations WHERE status='active'")
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()

def _stale_session_dirs(ttl: float) -> list[str]:
    out = []
    now = time.time()

    def _check_dir(p: str):
        if not os.path.isdir(p):
            return
        try:
            mtime = os.path.getmtime(p)
        except Exception:
            return
        if now - mtime > ttl:
            out.append(p)

    try:
        active_convs = _active_chat_conv_ids()
        chat_base = os.path.join(CHAT_CWD_BASE, "chat")
        if os.path.isdir(chat_base):
            for user_dir in os.listdir(chat_base):
                user_path = os.path.join(chat_base, user_dir)
                if not os.path.isdir(user_path):
                    continue
                for conv_dir in os.listdir(user_path):
                    conv_path = os.path.join(user_path, conv_dir)
                    if not os.path.isdir(conv_path):
                        continue
                    if conv_dir in active_convs:
                        continue
                    _check_dir(conv_path)
    except Exception as e:
        log.warning(f"sweeper chat dir scan failed: {e}")

    try:
        legacy_chat_base = os.path.join(config.WORKSPACE_DIR, "chat")
        if os.path.isdir(legacy_chat_base):
            for user_dir in os.listdir(legacy_chat_base):
                user_path = os.path.join(legacy_chat_base, user_dir)
                if not os.path.isdir(user_path):
                    continue
                for conv_dir in os.listdir(user_path):
                    conv_path = os.path.join(user_path, conv_dir)
                    if not os.path.isdir(conv_path):
                        continue
                    _check_dir(conv_path)
            try:
                if not os.listdir(legacy_chat_base):
                    os.rmdir(legacy_chat_base)
            except Exception as e:
                log.debug(f"sweeper: legacy chat dir cleanup skipped {legacy_chat_base!r}: {e}")
    except Exception as e:
        log.warning(f"sweeper legacy chat dir scan failed: {e}")

    try:
        feishu_base = os.path.join(config.WORKSPACE_DIR, "feishu")
        if os.path.isdir(feishu_base):
            for repo_dir in os.listdir(feishu_base):
                repo_path = os.path.join(feishu_base, repo_dir)
                if not os.path.isdir(repo_path):
                    continue
                for sess_dir in os.listdir(repo_path):
                    _check_dir(os.path.join(repo_path, sess_dir))
    except Exception as e:
        log.warning(f"sweeper feishu dir scan failed: {e}")

    try:
        vod_base = os.path.join(config.WORKSPACE_DIR, "vod")
        if os.path.isdir(vod_base):
            for entry in os.listdir(vod_base):
                entry_path = os.path.join(vod_base, entry)
                if not os.path.isdir(entry_path):
                    continue
                has_subdirs = any(os.path.isdir(os.path.join(entry_path, d))
                                  for d in os.listdir(entry_path))
                if has_subdirs:
                    for repo_dir in os.listdir(entry_path):
                        _check_dir(os.path.join(entry_path, repo_dir))
                else:
                    _check_dir(entry_path)
    except Exception as e:
        log.warning(f"sweeper vod dir scan failed: {e}")

    try:
        hist_base = os.path.join(config.WORKSPACE_DIR, "history")
        if os.path.isdir(hist_base):
            for account_dir in os.listdir(hist_base):
                account_path = os.path.join(hist_base, account_dir)
                if not os.path.isdir(account_path):
                    continue
                for entry in os.listdir(account_path):
                    entry_path = os.path.join(account_path, entry)
                    if not os.path.isdir(entry_path):
                        continue
                    has_subdirs = any(os.path.isdir(os.path.join(entry_path, d))
                                      for d in os.listdir(entry_path))
                    if has_subdirs:
                        for repo_dir in os.listdir(entry_path):
                            _check_dir(os.path.join(entry_path, repo_dir))
                    else:
                        _check_dir(entry_path)
    except Exception as e:
        log.warning(f"sweeper history dir scan failed: {e}")

    return out

def _pending_self_report_live_seqs(cursor, seqs, batch: int | None = None) -> set:
    if not seqs:
        return set()
    _batch = int(batch or _PROBE_BATCH)
    from datetime import datetime, timezone

    from src.domains.runtime.engine import liveness as _lv
    from src.domains.runtime.engine.health import parse_dt
    now_ts = datetime.now(timezone.utc).timestamp()
    out = set()
    pend = []
    for i in range(0, len(seqs), _batch):
        chunk = list(seqs)[i:i + _batch]
        ph = ",".join("?" * len(chunk))
        try:
            cursor.execute(
                f"SELECT event_seq, id, started_at, created_at, pending_since "
                f"FROM agent_tasks WHERE event_seq IN ({ph}) "
                "AND status='pending_self_report'", chunk)
            for _row in cursor.fetchall() or []:
                if _row[0] is None:
                    continue
                _since = None
                for _raw in (_row[2], _row[3], _row[4]):
                    if not str(_raw or "").strip():
                        continue
                    try:
                        _e = parse_dt(str(_raw))
                    except Exception:
                        _e = None
                    if _e is not None:
                        _since = float(_e)
                        break
                pend.append((_row[0], _row[1], _since))
        except Exception as e:
            log.error(f"sweeper: pending task probe failed for {len(chunk)} event seq(s), "
                      f"treat as not exempt: {e}")
    if not pend:
        return out
    ids = list(dict.fromkeys(r[1] for r in pend))
    stamps = {}
    hb_latest = {}
    from src.domains.runtime.engine.timeout_policy import (
        DEFAULT_SILENT_WINDOW_SECONDS as _HB_SILENT,
        derive_heartbeat_interval as _derive_hb_interval,
        derive_stale_window as _derive_stale_window,
    )

    def _hb_stale_window() -> float:
        _iv = _derive_hb_interval(_HB_SILENT, os.environ.get("RUNTIME_HEARTBEAT_INTERVAL"))
        _stale = None
        try:
            from src.domains.runtime.engine.timeout_policy import _positive_float
            _stale = _positive_float(os.environ.get("RUNTIME_STALE_WINDOW"))
        except Exception:
            _stale = None
        return _stale if _stale is not None else _derive_stale_window(_iv)
    for i in range(0, len(ids), _batch):
        chunk = ids[i:i + _batch]
        try:
            ph_hb = ",".join("?" * len(chunk))
            cursor.execute(
                f"SELECT task_id, created_at FROM task_messages "
                f"WHERE task_id IN ({ph_hb}) AND type='heartbeat' ORDER BY id DESC", chunk)
            for tid, created_at in cursor.fetchall() or []:
                if tid in hb_latest:
                    continue
                try:
                    _hb = parse_dt(str(created_at or ""))
                except Exception:
                    _hb = None
                if _hb is not None:
                    hb_latest[tid] = float(_hb)
        except Exception as e:
            log.error(f"sweeper: heartbeat probe failed for {len(chunk)} task(s), "
                      f"treat as no heartbeat: {e}")
    for i in range(0, len(ids), _batch):
        chunk = ids[i:i + _batch]
        ph_ids = ",".join("?" * len(chunk))
        try:
            cursor.execute(
                f"SELECT task_id, type, created_at FROM task_messages "
                f"WHERE task_id IN ({ph_ids}) ORDER BY id DESC", chunk)
            for tid, mtype, created_at in cursor.fetchall() or []:
                try:
                    _e = parse_dt(str(created_at or ""))
                except Exception:
                    _e = None
                if _e is None:
                    continue
                _d = stamps.setdefault(tid, {})
                if len(_d) >= 5:
                    continue
                _kind = _lv.classify_event(mtype)
                if _kind == "unknown":
                    continue
                _d.setdefault("last_activity_at", float(_e))
                if _kind == "tool_call":
                    _d.setdefault("last_tool_call_at", float(_e))
                    _d.setdefault("last_effective_progress_at", float(_e))
                    if "tool_open_since" not in _d:
                        _d["tool_open_since"] = (
                            float(_e) if str(mtype or "").strip().lower()
                            in _lv.TOOL_USE_EVENT_TYPES else None)
                elif _kind == "progress":
                    _d.setdefault("last_effective_progress_at", float(_e))
                elif _kind == "reasoning":
                    _d.setdefault("last_reasoning_at", float(_e))
        except Exception as e:
            log.error(f"sweeper: message probe failed for {len(chunk)} pending task(s), "
                      f"treat as not exempt: {e}")
    for seq, tid, since in pend:
        _d = stamps.get(tid) or {}
        if not _d:
            continue
        _judge = _lv.enforcement_due(
            now_epoch=now_ts, since_epoch=since,
            threshold=_lv.progress_stall_window_seconds(),
            last_activity_at=_d.get("last_activity_at"),
            last_tool_call_at=_d.get("last_tool_call_at"),
            last_reasoning_at=_d.get("last_reasoning_at"),
            last_effective_progress_at=_d.get("last_effective_progress_at"),
            tool_open_since=_d.get("tool_open_since"))
        if _judge["progress_verdict"] != _lv.PROGRESS_VERDICT_STALLED:
            out.add(seq)
            continue
        _hb = hb_latest.get(tid)
        _hb_alive = _hb is not None and (now_ts - _hb) <= _hb_stale_window()
        if _hb_alive and not _judge["due"]:
            out.add(seq)
    return out


_ACTIVE_EVENT_STATUSES = ("pending", "running", "dispatched")


def event_seqs_with_active_tasks(cursor, seqs) -> set:
    if not seqs:
        return set()
    seqs = list(seqs)
    ph = ",".join("?" * len(seqs))
    cursor.execute(
        f"SELECT DISTINCT event_seq FROM agent_tasks WHERE event_seq IN ({ph}) "
        "AND status IN ('queued','dispatched','running')", seqs)
    live = {r[0] for r in cursor.fetchall()}
    live |= _pending_self_report_live_seqs(cursor, seqs)
    return live


def _event_active(cursor, seq) -> bool:
    try:
        cursor.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = cursor.fetchone()
        return bool(row) and (row[0] or "") in _ACTIVE_EVENT_STATUSES
    except Exception:
        return True


_RESULT_CODE_RE = None


def _result_has_code_prefix(result) -> bool:
    global _RESULT_CODE_RE
    if _RESULT_CODE_RE is None:
        import re as _re
        _RESULT_CODE_RE = _re.compile(r"^\[[A-Za-z0-9_.-]+\]")
    return bool(_RESULT_CODE_RE.match(str(result or "").strip()))


def _read_event_attribution(cursor, seq) -> dict:
    row = None
    try:
        cursor.execute(
            "SELECT result, payload, failure_info FROM events WHERE seq=?", (seq,))
        row = cursor.fetchone()
    except Exception:
        try:
            cursor.execute("SELECT result, payload FROM events WHERE seq=?", (seq,))
            _r = cursor.fetchone()
            row = (_r[0], _r[1], None) if _r else None
        except Exception:
            row = None
    if not row:
        return {"result": "", "error_code": "", "diag_code": "",
                "attributed": False}
    import json as _json
    _result, _payload_raw, _fi_raw = row[0], row[1], row[2]
    _error_code = ""
    if _fi_raw:
        try:
            _fi = _json.loads(_fi_raw) if isinstance(_fi_raw, str) else _fi_raw
            if isinstance(_fi, dict):
                _error_code = str(_fi.get("error_code") or "").strip()
        except Exception:
            pass
    _diag_code = ""
    if _payload_raw:
        try:
            _payload = _json.loads(_payload_raw) if isinstance(_payload_raw, str) else _payload_raw
            if isinstance(_payload, dict) and isinstance(_payload.get("_fail_diag"), dict):
                _diag_code = str(_payload["_fail_diag"].get("code") or "").strip()
        except Exception:
            pass
    _attributed = bool(_result_has_code_prefix(_result) or _error_code or _diag_code)
    return {"result": str(_result or ""), "error_code": _error_code,
            "diag_code": _diag_code, "attributed": _attributed}


_EVENTS_FAILURE_INFO_SUPPORTED = None


def _events_supports_failure_info(cursor) -> bool:
    global _EVENTS_FAILURE_INFO_SUPPORTED
    if _EVENTS_FAILURE_INFO_SUPPORTED is None:
        try:
            cursor.execute("SELECT failure_info FROM events WHERE 1=0")
            _EVENTS_FAILURE_INFO_SUPPORTED = True
        except Exception:
            _EVENTS_FAILURE_INFO_SUPPORTED = False
    return _EVENTS_FAILURE_INFO_SUPPORTED


def _derive_attributed_result(attr: dict, fallback_txt: str) -> str:
    _code = str((attr or {}).get("error_code") or (attr or {}).get("diag_code") or "").strip()
    return f"[{_code}] {fallback_txt}" if _code else fallback_txt


def _recover_one_stuck_event(cursor, seq, now_iso: str, *, has_task_row: bool) -> int:
    _txt = _TIMEOUT_TXT if has_task_row else _NO_TASK_TXT
    _attr = _read_event_attribution(cursor, seq) or {}
    if _attr.get("attributed"):
        _result_now = str(_attr.get("result") or "").strip()
        _derived = _result_now or _derive_attributed_result(_attr, _txt)
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=COALESCE(exit_code, 1), "
            "completed_at=CASE WHEN completed_at IS NULL OR completed_at='' "
            "THEN ? ELSE completed_at END, "
            "result=CASE WHEN result IS NULL OR result='' THEN ? ELSE result END "
            "WHERE seq=? AND status IN ('pending','running')",
            (now_iso, _derived, seq))
        return cursor.rowcount
    _fi_json = None
    _error_code = "" if has_task_row else "NO_TASK_ROW"
    try:
        from src.domains.runtime.agents.failure_info import (
            build_failure_info, failure_info_json,
        )
        _fi = build_failure_info(
            error_type="TaskRowMissing" if not has_task_row else "TaskTimeout",
            phase="dispatch" if not has_task_row else "timeout",
            message=_txt, exit_code=1, error_code=_error_code)
        _fi_json = failure_info_json(_fi)
    except Exception as _fe:
        log.warning(f"sweeper: build failure_info failed for seq={seq}: {_fe}")
    if _fi_json is not None and _events_supports_failure_info(cursor):
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=1, completed_at=?, result=?, "
            "failure_info=? WHERE seq=? AND status IN ('pending','running') "
            "AND (result IS NULL OR result='')",
            (now_iso, _txt, _fi_json, seq))
    else:
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=1, completed_at=?, result=? "
            "WHERE seq=? AND status IN ('pending','running') "
            "AND (result IS NULL OR result='')",
            (now_iso, _txt, seq))
    return cursor.rowcount


def _recover_stuck_events(dead: list, terminal_by_seq: dict, now_iso: str) -> int:
    from src.domains.runtime.engine import cascade as _cascade
    from src.domains.runtime.engine.service import (
        CASCADE_SKIPPED, _cascade_event_terminal, _cascade_retry_decision,
        _cascade_retry_sleep)
    fixed = 0
    failed_seqs: list = []
    with _sweep_cursor() as _c:
        _with_task_rows = set()
        try:
            _ph = ",".join("?" * len(dead))
            _c.execute(f"SELECT DISTINCT event_seq FROM agent_tasks WHERE event_seq IN ({_ph})", dead)
            _with_task_rows = {r[0] for r in _c.fetchall()}
        except Exception as _we:
            log.warning(f"sweeper: with-task lookup failed: {_we}")
        _c2 = _second_sweep_cursor(_c)
        for s in dead:
            try:
                if s in terminal_by_seq:
                    _st, _ec, _tid = terminal_by_seq[s]
                    _out = _cascade_event_terminal(
                        _c2, s, _st, exit_code=_ec, task_id=_tid,
                        failure_phase=("cancelled"
                                       if str(_st or "").strip() == "cancelled"
                                       else ""),
                        triggered_by=_cascade.TRIGGER_SWEEPER)
                    if _out is CASCADE_SKIPPED:
                        log.debug(f"sweeper: seq={s} cascade skipped (backoff or active "
                                  f"controller still owns convergence), retry next round")
                        continue
                    if _out:
                        fixed += 1
                        continue
                    if _event_active(_c2, s):
                        log.warning(
                            f"sweeper: per-seq cascade did not converge for seq={s}, "
                            f"degrading to per-seq retry")
                        failed_seqs.append(s)
                    continue
                fixed += _recover_one_stuck_event(
                    _c2, s, now_iso, has_task_row=s in _with_task_rows)
            except Exception as _se:
                log.warning(f"sweeper: per-seq recovery failed for seq={s}: {_se}")
                failed_seqs.append(s)
        _commit()
    if not failed_seqs:
        return fixed
    _bulk_seqs: list = []
    for s in failed_seqs:
        _attempt = 0
        _lock_deadline = 0.0
        while True:
            _attempt += 1
            _outcome = None
            try:
                with _sweep_cursor() as _fc:
                    _fc.execute(
                        "SELECT status, exit_code, id FROM agent_tasks WHERE event_seq=? "
                        "AND status IN ('completed','failed','cancelled') "
                        "ORDER BY created_at ASC", (s,))
                    _rows = _fc.fetchall()
                    if not _rows:
                        _fc.execute("SELECT 1 FROM agent_tasks WHERE event_seq=? LIMIT 1", (s,))
                        fixed += _recover_one_stuck_event(
                            _fc, s, now_iso, has_task_row=bool(_fc.fetchone()))
                        break
                    _outcome = _cascade_event_terminal(
                        _fc, s, _rows[-1][0], exit_code=_rows[-1][1],
                        task_id=_rows[-1][2], ignore_backoff=True,
                        failure_phase=("cancelled"
                                       if str(_rows[-1][0] or "").strip() == "cancelled"
                                       else ""),
                        triggered_by=_cascade.TRIGGER_SWEEPER)
                if _outcome is CASCADE_SKIPPED:
                    log.debug(f"sweeper: seq={s} cascade skipped, retry next round")
                    break
                if _outcome:
                    fixed += 1
                    break
            except Exception as _de:
                log.error(f"sweeper: degraded per-seq recovery failed for seq={s}: {_de}")
                _bulk_seqs.append(s)
                break
            _can_retry, _retry_delay, _lock_deadline = _cascade_retry_decision(
                s, _attempt, _lock_deadline, 1)
            if not _can_retry:
                log.debug(f"sweeper: cascade retry failed for terminal "
                          f"task of seq={s}, leave running for next round")
                break
            _cascade_retry_sleep(s, _attempt, _retry_delay, what="sweeper")
    if _bulk_seqs:
        _ph3 = ",".join("?" * len(_bulk_seqs))
        try:
            with _sweep_cursor() as _bc:
                _bc.execute(
                    f"UPDATE events SET status='failed', exit_code=1, completed_at=?, "
                    f"result=? WHERE seq IN ({_ph3}) AND status IN ('pending','running')",
                    (now_iso, _TIMEOUT_TXT, *_bulk_seqs))
                fixed += _bc.rowcount
                _commit()
            log.error(f"sweeper: last-resort bulk recovery hit {len(_bulk_seqs)} "
                      f"seq(s) after per-seq degradation failed (check DB health): "
                      f"{_bulk_seqs}")
        except Exception as _be:
            log.error(f"sweeper: last-resort bulk recovery failed for seq(s) "
                      f"{_bulk_seqs}: {_be}")
    return fixed


def _recover_dead_events(dead: list) -> int:
    from datetime import datetime, timezone
    if not dead:
        return 0
    ph = ",".join("?" * len(dead))
    now_iso = datetime.now(timezone.utc).isoformat()
    _terminal_by_seq = {}
    try:
        with _sweep_cursor() as _tc:
            _tc.execute(
                f"SELECT event_seq, status, exit_code, id FROM agent_tasks "
                f"WHERE event_seq IN ({ph}) AND status IN ('completed','failed','cancelled') "
                f"ORDER BY created_at ASC", dead)
            for _s, _st, _ec, _tid in _tc.fetchall():
                _terminal_by_seq[_s] = (_st, _ec, _tid)
    except Exception as _te:
        log.warning(f"sweeper: terminal task lookup failed: {_te}")
    fixed = _recover_stuck_events(dead, _terminal_by_seq, now_iso)
    if fixed:
        log.info(f"sweeper: recovered {fixed} stuck running event(s): {dead}")
    try:
        from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
        for _seq in dead:
            cancel_direct_task(_seq)
    except Exception as e:
        log.warning(f"sweeper: cancel_direct_task failed: {e}")
    return fixed


def _converge_timeline_events(no_start_minutes: int = 10) -> int:
    from datetime import datetime, timezone
    fixed = 0
    try:
        now_local = datetime.now()
        cut = (now_local - timedelta(minutes=no_start_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        ph = ",".join("?" * len(_TIMELINE_EVENT_TYPES))
        with _sweep_cursor() as c:
            c.execute(
                "SELECT seq, event_type, payload, result FROM events "
                "WHERE status IN ('pending','running') AND event_type IN (" + ph + ") "
                "AND (started_at IS NULL OR started_at='') AND created_at < ?",
                (*_TIMELINE_EVENT_TYPES, cut))
            rows = c.fetchall()
        if not rows:
            return 0
        _terminal = ("completed", "failed", "cancelled", "timeout", "timeout_failed")
        now_iso = datetime.now(timezone.utc).isoformat()
        for seq, _etype, payload, result in rows:
            ref_task, ref_seq, st = "", 0, ""
            try:
                _p = json.loads(payload or "{}")
                if isinstance(_p, dict):
                    ref_task = str(_p.get("task_id") or "")
                    ref_seq = int(_p.get("event_seq") or 0)
            except Exception as _pe:
                log.debug(f"sweeper: timeline payload unparsable seq={seq}: {_pe}")
            try:
                with _sweep_cursor() as c:
                    if ref_task:
                        c.execute("SELECT status FROM agent_tasks WHERE id=?", (ref_task,))
                        _r = c.fetchone()
                        st = str((_r[0] if _r else "") or "")
                    if not st and ref_seq:
                        c.execute("SELECT status FROM events WHERE seq=?", (int(ref_seq),))
                        _r = c.fetchone()
                        st = str((_r[0] if _r else "") or "")
                    if st not in _terminal:
                        continue
                    if st == "timeout_failed":
                        st = "timeout"
                    _txt = result or _TIMELINE_REF_TXT.format(tid=ref_task or f"seq={ref_seq}",
                                                              st=st)
                    c.execute(
                        "UPDATE events SET status=?, completed_at=?, result=? "
                        "WHERE seq=? AND status IN ('pending','running')",
                        (st, now_iso, _txt, seq))
                    fixed += c.rowcount if c.rowcount and c.rowcount > 0 else 0
            except Exception as e:
                log.warning(f"sweeper: timeline converge failed seq={seq}: {e}")
        if fixed:
            _commit()
    except Exception as e:
        log.warning(f"sweeper: timeline converge scan failed: {e}")
    return fixed


def sweep_stuck_events_once(no_start_minutes: int = 10, stale_minutes: int = 30) -> int:
    from datetime import datetime, timezone, timedelta
    fixed = 0
    try:
        _grace_min = _restart_grace_minutes()
        if _grace_min > 0 and (time.time() - _PROCESS_STARTED_AT) < _grace_min * 60:
            log.info(
                f"sweeper: restart grace window active "
                f"({time.time() - _PROCESS_STARTED_AT:.0f}s since process start "
                f"< {_grace_min:.0f}min) — skip stuck-event recovery this round")
            return 0
        now_local = datetime.now()
        no_start_cut = (now_local - timedelta(minutes=no_start_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        now_utc = datetime.now(timezone.utc)
        stale_cut = (now_utc - timedelta(minutes=stale_minutes)).isoformat()
        fixed += _converge_timeline_events(no_start_minutes)
        _tl = _TIMELINE_EVENT_TYPES
        _tl_ph = ",".join("?" * len(_tl))
        with _sweep_cursor() as c:
            c.execute(
                "SELECT seq FROM events WHERE status IN ('pending','running') AND "
                "(started_at IS NULL OR started_at='') AND created_at < ? "
                "AND event_type NOT IN (" + _tl_ph + ")",
                (no_start_cut, *_tl))
            seqs = [r[0] for r in c.fetchall()]
            c.execute(
                "SELECT seq FROM events WHERE status IN ('pending','running') AND started_at != '' "
                "AND started_at IS NOT NULL AND started_at < ? "
                "AND event_type NOT IN (" + _tl_ph + ")",
                (stale_cut, *_tl))
            seqs += [r[0] for r in c.fetchall()]
        seqs = list(dict.fromkeys(seqs))
        if not seqs:
            return fixed
        with _sweep_cursor() as c:
            live = event_seqs_with_active_tasks(c, seqs)
        dead = [s for s in seqs if s not in live]
        if dead:
            ph2 = ",".join("?" * len(dead))
            now_iso = now_utc.isoformat()
            _terminal_by_seq = {}
            try:
                with _sweep_cursor() as _tc:
                    _tc.execute(
                        f"SELECT event_seq, status, exit_code, id FROM agent_tasks "
                        f"WHERE event_seq IN ({ph2}) AND status IN ('completed','failed','cancelled') "
                        f"ORDER BY created_at ASC", dead)
                    for _s, _st, _ec, _tid in _tc.fetchall():
                        _terminal_by_seq[_s] = (_st, _ec, _tid)
            except Exception as _te:
                log.warning(f"sweeper: terminal task lookup failed: {_te}")
            fixed += _recover_stuck_events(dead, _terminal_by_seq, now_iso)
            if fixed:
                log.info(f"sweeper: recovered {fixed} stuck running event(s): {dead}")
            try:
                from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
                for _seq in dead:
                    cancel_direct_task(_seq)
            except Exception as e:
                log.warning(f"sweeper: cancel_direct_task failed: {e}")
    except Exception as e:
        log.warning(f"sweeper event recovery failed: {e}")
    return fixed


def recover_stale_running_events(seqs) -> int:
    return _recover_dead_events(list(dict.fromkeys(seqs)))
from src.domains.runtime.engine.delivery_verify import _dt_age_minutes

def _task_idle_minutes(c, task_id, now: float) -> float | None:
    try:
        row = c.execute("SELECT MAX(created_at) FROM task_messages WHERE task_id=?",
                        (task_id,)).fetchone()
    except Exception as _e:
        log.debug(f"sweeper: task {task_id} message idle probe failed: {_e}")
        return None
    ts = row[0] if row else None
    return _dt_age_minutes(ts, now) if ts else None


def sweep_stuck_agent_tasks_once(queued_stale_minutes: int | None = None,
                                 dead_runtime_minutes: int | None = None,
                                 long_running_minutes: int | None = None,
                                 idle_running_minutes: int | None = None) -> int:
    from datetime import datetime, timezone, timedelta
    now = time.time()
    q_stale = _QUEUED_STALE_MINUTES if queued_stale_minutes is None else int(queued_stale_minutes)
    d_stale = _DEAD_RUNTIME_MINUTES if dead_runtime_minutes is None else int(dead_runtime_minutes)
    l_stale = _long_running_minutes() if long_running_minutes is None else int(long_running_minutes)
    i_stale = _RUNNING_IDLE_MINUTES if idle_running_minutes is None else int(idle_running_minutes)
    if l_stale <= d_stale:
        l_stale = d_stale

    _grace_min = _restart_grace_minutes()
    _grace_active = (_grace_min > 0
                     and (time.time() - _PROCESS_STARTED_AT) < _grace_min * 60)
    if _grace_active:
        log.info(f"sweeper: restart grace window active "
                 f"({time.time() - _PROCESS_STARTED_AT:.0f}s since process start "
                 f"< {_grace_min:.0f}min) — skip dead-runtime task judgement this round")

    online: set = set()
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id FROM agent_runtimes WHERE status='online'")
            online = {r[0] for r in c.fetchall()}
    except Exception as e:
        log.warning(f"sweeper agent_tasks runtime scan failed: {e}")
        return 0

    dead: list = []
    dead_runtime_candidates: list = []
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id, event_seq, runtime_id, created_at, started_at, status, "
                      "stream_ended, self_reported, exit_code, runtime_session_id "
                      "FROM agent_tasks WHERE status IN ('queued','dispatched','running')")
            for tid, event_seq, rid, created_at, started_at, status, stream_ended, self_reported, exit_code, rt_session in c.fetchall():
                if stream_ended == 1 and self_reported == 1:
                    if int(exit_code or 0) == 0:
                        dead.append((tid, event_seq, _DUAL_SIGNAL_OK_TXT, rid, True))
                    else:
                        dead.append((tid, event_seq, _DUAL_SIGNAL_TXT, rid, False))
                elif status == "queued":
                    age = _dt_age_minutes(created_at, now)
                    if age is not None and age >= q_stale:
                        dead.append((tid, event_seq, _QUEUED_STALE_TXT, rid, False))
                elif status in ("dispatched", "running"):
                    age = _dt_age_minutes(started_at, now)
                    if age is not None and age >= l_stale:
                        dead.append((tid, event_seq, _LONG_RUNNING_TXT, rid, False))
                    elif (rid and rid != 0 and rid not in online
                          and age is not None and age >= d_stale):
                        if not _grace_active:
                            dead_runtime_candidates.append((tid, event_seq, rid, age))
                    elif str(rt_session or "").strip():
                        _age = age if age is not None else _dt_age_minutes(created_at, now)
                        if _age is not None:
                            _idle = _task_idle_minutes(c, tid, now)
                            if _idle is None:
                                _idle = _age
                            if _idle >= i_stale:
                                dead.append((tid, event_seq, _IDLE_RUNNING_TXT, rid, False))
    except Exception as e:
        log.warning(f"sweeper agent_tasks scan failed: {e}")
        return 0

    if dead_runtime_candidates:
        _runtime_ids = sorted({int(_rid) for _, _, _rid, _ in dead_runtime_candidates})
        _evidence: dict = {}
        try:
            with _sweep_cursor() as c:
                for _i in range(0, len(_runtime_ids), _PROBE_BATCH):
                    _batch = _runtime_ids[_i:_i + _PROBE_BATCH]
                    _ph = ",".join("?" * len(_batch))
                    c.execute(f"SELECT id, status, last_seen_at FROM agent_runtimes "
                              f"WHERE id IN ({_ph})", _batch)
                    for _rid, _status, _last_seen in c.fetchall():
                        _evidence[_rid] = (_status or "", _last_seen)
        except Exception as e:
            log.warning(f"sweeper dead-runtime second-pass probe failed: {e}")

        _confirmed: list = []
        _confirmed_runtime_ids: set = set()
        for tid, event_seq, rid, _age in dead_runtime_candidates:
            _ev = _evidence.get(int(rid))
            if not _ev:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} record missing on "
                         f"second check, evidence insufficient)")
                continue
            _rt_status, _last_seen = _ev
            if str(_rt_status).strip().lower() != "offline":
                log.info(f"sweeper: defer task {tid} (runtime #{rid} second check status="
                         f"{_rt_status!r}, not confirmed offline)")
                continue
            _ls_age = _dt_age_minutes(_last_seen, now)
            if _ls_age is None:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} last_seen_at missing, "
                         f"evidence insufficient)")
                continue
            if _ls_age < d_stale:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} last heartbeat "
                         f"{_ls_age:.0f}min ago < {d_stale}min, recent activity)")
                continue
            _confirmed.append((tid, event_seq, rid, _last_seen, _ls_age))
            _confirmed_runtime_ids.add(int(rid))

        _batch_threshold = _sweeper_env_int("SWEEPER_DEAD_RUNTIME_BATCH_THRESHOLD", 3, minimum=0)
        if _batch_threshold > 0 and len(_confirmed_runtime_ids) >= _batch_threshold:
            _summary = ", ".join(
                f"#{_rid}:{(_evidence.get(_rid) or ('?', '?'))[1] or 'never'}"
                for _rid in sorted(_confirmed_runtime_ids))
            log.error(
                f"sweeper: dead-runtime batch alert — {len(_confirmed_runtime_ids)} runtime(s) "
                f"confirmed offline in one round (>= {_batch_threshold}); recycling "
                f"{len(_confirmed)} confirmed dead task(s), deferring "
                f"{len(dead_runtime_candidates) - len(_confirmed)} unconfirmed candidate(s); "
                f"runtimes={_summary}")
        for tid, event_seq, rid, _last_seen, _ls_age in _confirmed:
            dead.append((tid, event_seq,
                         _dead_runtime_reason(rid, _last_seen, _ls_age, d_stale),
                         rid, False))

    if not dead:
        return 0
    fixed = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with _sweep_cursor() as c:
            for tid, event_seq, txt, rid, _ok in dead:
                try:
                    _final = "completed" if _ok else "failed"
                    _code = 0 if _ok else 1
                    if event_seq:
                        c.execute("UPDATE events SET status=?, exit_code=?, completed_at=?, result=? "
                                  "WHERE seq=? AND status IN ('pending','running')",
                                  (_final, _code, now_iso, txt, event_seq))
                    c.execute("UPDATE agent_tasks SET status=?, exit_code=?, completed_at=?, "
                              "errors=?, result_text=? WHERE id=? "
                              "AND status IN ('queued','dispatched','running')",
                              (_final, _code, now_iso, txt, txt, tid))
                    if c.rowcount > 0 and rid and rid != 0:
                        try:
                            from src.domains.runtime.engine.service import release_busy_slot
                            release_busy_slot(rid, cursor=c)
                        except Exception as _le:
                            log.warning(f"sweeper agent_tasks release busy slot {tid} failed: {_le}")
                    fixed += c.rowcount
                except Exception as e:
                    log.warning(f"sweeper agent_tasks recycle {tid} failed: {e}")
            _commit()
    except Exception as e:
        log.warning(f"sweeper agent_tasks recycle commit failed: {e}")
    if fixed:
        log.info(f"sweeper: recycled {fixed} stuck agent_task(s): "
                 f"{[(t, 'completed' if ok else 'failed') for t, _, _, _, ok in dead]}")
    return fixed


_DEFAULT_BUNDLE_MAX_BYTES = 2 * 1024 ** 3
_DEFAULT_BUILD_CACHE_MAX_BYTES = 2 * 1024 ** 3


def _sweeper_env_int(name: str, default: int, minimum: int = 0) -> int:
    """env 整数（``minimum`` 下限）；非数字与非有限值（inf/nan）一律回退默认。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, int(val))


def _path_size_bytes(path: str) -> int:
    """目录/文件体积（canonical 实现在 ``worktree_guard.path_size_bytes``）。

    Issue #5263 QA Dedupe：与归档回收侧共用同一实现，不再各写一份。
    """
    from src.domains.runtime.engine import worktree_guard
    return worktree_guard.path_size_bytes(path)


def _iter_reset_archives(workspace: str | None = None):
    root = workspace or config.WORKSPACE_DIR
    if not os.path.isdir(root):
        return

    def _subdirs(path: str) -> list:
        try:
            return sorted(n for n in os.listdir(path)
                          if os.path.isdir(os.path.join(path, n)))
        except OSError:
            return []

    def _has_grape(path: str) -> bool:
        return os.path.isdir(os.path.join(path, ".grape"))

    repo_dirs: list = []
    for l1 in _subdirs(root):
        p1 = os.path.join(root, l1)
        if _has_grape(p1):
            repo_dirs.append(p1)
            continue
        for l2 in _subdirs(p1):
            p2 = os.path.join(p1, l2)
            if _has_grape(p2):
                repo_dirs.append(p2)
                continue
            for l3 in _subdirs(p2):
                p3 = os.path.join(p2, l3)
                if _has_grape(p3):
                    repo_dirs.append(p3)
    for repo_dir in repo_dirs:
        archive_root = os.path.join(repo_dir, ".grape", "archive")
        for issue_name in _subdirs(archive_root):
            issue_dir = os.path.join(archive_root, issue_name)
            yield issue_dir, [os.path.join(issue_dir, d) for d in _subdirs(issue_dir)]


def _repo_key_for_archive_root(archive_root: str,
                               workspace: str | None = None) -> str:
    base = os.path.abspath(workspace or config.WORKSPACE_DIR)
    rel = os.path.relpath(os.path.abspath(archive_root), base)
    if rel == "." or rel.startswith(os.pardir):
        return ""
    parts = [p for p in rel.split(os.sep) if p]
    if len(parts) >= 2 and parts[-2:] == [".grape", "archive"]:
        parts = parts[:-2]
    if len(parts) < 3:
        return ""
    provider = parts[0]
    bare = "/".join(parts[1:])
    return f"{provider}:{bare}"


def _enforce_archive_repo_total_caps(workspace: str | None = None) -> tuple[int, int]:
    from src.domains.runtime.engine import worktree_guard
    roots: dict = {}
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        roots[os.path.dirname(issue_dir)] = True
    cleaned = failed = 0
    freed = 0
    for archive_root in roots:
        try:
            stats = worktree_guard.enforce_archive_capacity(
                archive_root,
                repo_key=_repo_key_for_archive_root(archive_root, workspace))
            cleaned += int(stats.get("removed") or 0)
            freed += int(stats.get("bytes_freed") or 0)
        except Exception as e:
            failed += 1
            log.warning(f"sweeper archive total-capacity failed {archive_root}: {e}")
    if cleaned or failed:
        log.info(f"sweeper archive total-capacity cleaned {cleaned} issue dir(s) "
                 f"freed={freed}B failed={failed}")
    return cleaned, failed


def _prune_bundle_retention(workspace: str | None = None) -> tuple[int, int]:
    """归档 bundle 保留上限：三层淘汰交回 worktree_guard，这里只做全局字节回收。

    - 年龄 / 单工作区总量 / 份数三层保留（``GRAPE_WORKTREE_ARCHIVE_KEEP_DAYS``
      / ``_MAX_MB`` / ``_KEEP``）只存在于归档侧 canonical 实现
      ``worktree_guard.prune_archive_retention``，本 sweeper 每个 archive root
      直接复用，**不另立 ``SWEEPER_*`` 开关**：两个 env 控同一策略必然分叉
      （QA #2259 Required-1）。
    - 只处理 ``worktree_guard.archive_snapshot_dirs``（``_SNAPSHOT_NAME_RE`` 命中）的
      时间戳快照目录；bundle/patch/manifest 文件与运维手工放在同层的目录一律不碰。
    - 全局字节上限回收时 **每 issue 最新一份永不删除**：bundle 是 reset 后未推送
      commit / 未提交改动 / 未跟踪文件的唯一副本，磁盘压力下宁超上限也不丢副本
      （QA #2259 Required-2）。
    - 删除的份随后交 ``worktree_guard.repoint_issue_records`` 重指向：记录不得
      引用已删快照（无幸存者则清空该字段）。

    返回 ``(cleaned, failed)``。
    """
    max_bytes = _sweeper_env_int("SWEEPER_BUNDLE_MAX_BYTES",
                                 _DEFAULT_BUNDLE_MAX_BYTES)
    cleaned = 0
    failed = 0
    from src.domains.runtime.engine import worktree_guard
    _roots = set()
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        _roots.add(os.path.dirname(issue_dir))
        try:
            cleaned += worktree_guard.prune_wip_snapshots(issue_dir)
        except Exception as e:
            failed += 1
            log.warning(f"sweeper wip prune failed {issue_dir}: {e}")
    for root in sorted(_roots):
        try:
            cleaned += worktree_guard.prune_archive_retention(root)
        except Exception as e:
            failed += 1
            log.warning(f"sweeper archive retention failed {root}: {e}")
    entries: list[tuple[float, str, str, bool]] = []
    deleted: dict = {}
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        snapshots = worktree_guard.archive_snapshot_dirs(issue_dir)
        if not snapshots:
            continue
        newest = ""
        for path in reversed(snapshots):
            if worktree_guard._dir_size_bytes(path):
                newest = path
                break
        for path in snapshots:
            try:
                ts = os.path.getmtime(path)
            except OSError:
                ts = 0.0
            entries.append((ts, path, issue_dir, path == newest))
    if max_bytes > 0 and entries:
        total = sum(_path_size_bytes(path) for _ts, path, _i, _keep in entries)
        for _ts, path, issue_dir, protected in sorted(entries, key=lambda t: t[0]):
            if total <= max_bytes:
                break
            if protected:
                continue
            size = _path_size_bytes(path)
            try:
                shutil.rmtree(path, ignore_errors=False)
                total -= size
                cleaned += 1
                deleted.setdefault(issue_dir, set()).add(os.path.abspath(path))
            except Exception as e:
                failed += 1
                log.warning(f"sweeper bundle max-bytes prune failed {path}: {e}")
        for issue_dir, gone in deleted.items():
            try:
                worktree_guard.repoint_issue_records(issue_dir, gone)
            except Exception as e:
                failed += 1
                log.warning(f"sweeper archive record repoint failed {issue_dir}: {e}")
        if total > max_bytes:
            log.info(f"sweeper bundle retention stops at per-issue floor: "
                     f"{total}B > max {max_bytes}B (newest bundle per issue is kept)")
    if cleaned:
        log.info(f"sweeper bundle retention cleaned {cleaned} archive snapshot(s) "
                 f"(max={max_bytes}B)")
    return cleaned, failed

def _archive_gc_retention(workspace: str | None = None) -> tuple[int, int]:
    from src.domains.runtime.engine import worktree_guard
    roots: list[str] = []
    seen: set[str] = set()
    cleaned = failed = 0
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        root = os.path.dirname(issue_dir)
        if root in seen:
            continue
        seen.add(root)
        roots.append(root)
    for root in roots:
        try:
            stats = worktree_guard.archive_gc(root)
            cleaned += int(stats.get("removed", 0))
        except Exception as e:
            failed += 1
            log.warning(f"sweeper archive gc failed {root}: {e}")
    if cleaned:
        log.info(f"sweeper archive gc removed {cleaned} issue dir(s) "
                 f"across {len(roots)} repo archive root(s)")
    return cleaned, failed


def _build_cache_root() -> str:
    env = (os.environ.get("SWEEPER_BUILD_CACHE_ROOT") or "").strip()
    if env:
        return env
    try:
        from src.domains.runtime.engine.os_adapter import bun_cache_dir
        return bun_cache_dir()
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".cache", "grape", "bun-compile")


def _prune_build_cache_retention(root: str | None = None) -> tuple[int, int]:
    max_bytes = _sweeper_env_int("SWEEPER_BUILD_CACHE_MAX_BYTES",
                                 _DEFAULT_BUILD_CACHE_MAX_BYTES)
    root = root or _build_cache_root()
    if max_bytes <= 0 or not os.path.isdir(root):
        return 0, 0
    entries: list[tuple[float, str, int]] = []
    try:
        names = os.listdir(root)
    except OSError as e:
        log.warning(f"sweeper build cache scan failed {root}: {e}")
        return 0, 1
    for name in names:
        path = os.path.join(root, name)
        try:
            entries.append((os.path.getmtime(path), path, _path_size_bytes(path)))
        except OSError:
            continue
    entries.sort(key=lambda t: t[0])
    total = sum(e[2] for e in entries)
    cleaned = failed = 0
    for _ts, path, size in entries:
        if total <= max_bytes:
            break
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=False)
            else:
                os.remove(path)
            total -= size
            cleaned += 1
        except Exception as e:
            failed += 1
            log.warning(f"sweeper build cache prune failed {path}: {e}")
    if cleaned:
        log.info(f"sweeper build cache retention cleaned {cleaned} entrie(s) "
                 f"under {root} (max={max_bytes}B)")
    return cleaned, failed


def _local_device_name() -> str:
    name = (os.environ.get("RUNTIME_DEVICE_NAME") or "").strip()
    if name:
        return name
    try:
        from src.domains.runtime.engine.os_adapter import hostname
        return (hostname() or "").strip()
    except Exception:
        return ""


def _mark_local_disk_pressure(state: str) -> int:
    device = _local_device_name()
    if not device:
        return 0
    try:
        with _sweep_cursor() as c:
            c.execute("UPDATE runtime_credentials SET disk_pressure_state=? "
                      "WHERE device_name=? AND status != 'revoked'",
                      (state, device))
            return c.rowcount or 0
    except Exception as e:
        log.debug(f"sweeper disk pressure state update skipped: {e}")
        return 0



_codearts_residual_snapshot = {"codearts_tasks_residual_dirs": 0,
                               "codearts_tasks_residual_bytes": 0}


def codearts_tasks_metrics_snapshot() -> dict:
    return dict(_codearts_residual_snapshot)


def _codearts_tasks_base() -> str:
    return (os.environ.get("CODEARTS_TASKS_DIR") or "").strip() or "/var/cache/codearts-tasks"


def _codearts_dir_size(path: str) -> int:
    try:
        return int(_tmp_janitor_size(path))
    except Exception:
        return 0


def _reclaim_codearts_dir(path: str, ttl: float, now: float) -> bool:
    import shutil as _shutil
    try:
        if now - os.path.getmtime(path) < ttl:
            return False
        _shutil.rmtree(path, ignore_errors=True)
        if os.path.exists(path):
            log.warning(f"sweeper codearts task dir not fully removed: {path}")
            return False
    except Exception as e:
        log.warning(f"sweeper codearts task dir cleanup failed {path}: {e}")
        return False
    return True


def _sweep_codearts_task_dirs(now: float | None = None, roots=None, probe=None) -> int:
    ttl_days = _sweeper_env_int("SWEEPER_CODEARTS_TASKS_TTL_DAYS", 3, minimum=1)
    ttl = ttl_days * 86400
    _now = time.time() if now is None else float(now)
    bases = list(roots) if roots is not None else [_codearts_tasks_base()]
    _lookup_ok, active = probe if probe is not None else _query_active_task_ids()
    cleaned = 0
    residual_dirs = 0
    residual_bytes = 0
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError as e:
            log.warning(f"sweeper codearts tasks scan failed {base}: {e}")
            continue
        for name in names:
            path = os.path.join(base, name)
            try:
                if os.path.islink(path) or not os.path.isdir(path):
                    continue
            except OSError:
                continue
            size = _codearts_dir_size(path)
            if _lookup_ok and name in active:
                continue
            residual_dirs += 1
            residual_bytes += size
            if not _lookup_ok:
                continue
            if _reclaim_codearts_dir(path, ttl, _now):
                cleaned += 1
                residual_dirs -= 1
                residual_bytes -= size
    _codearts_residual_snapshot["codearts_tasks_residual_dirs"] = residual_dirs
    _codearts_residual_snapshot["codearts_tasks_residual_bytes"] = residual_bytes
    if cleaned or residual_dirs:
        log.info(f"sweeper: codearts task dirs reclaimed={cleaned} "
                 f"residual={residual_dirs} bytes={residual_bytes} ttl={ttl_days}d")
    return cleaned


def _sweep_opencode_state_db() -> dict:
    from src.domains.runtime.engine import opencode_state_maintenance as _oc
    result = _oc.check_state_db_size()
    cleaned = 1 if result.result == "ok" and result.freed_bytes > 0 else 0
    return {"cleaned": cleaned, "result": result.result, "reason": result.reason,
            "freed_bytes": result.freed_bytes}


def _prune_issue_archive_retention(workspace: str | None = None,
                                   now: float | None = None) -> dict:
    res = {"per_issue_dirs": 0, "per_issue_bytes": 0, "issue_dirs": 0,
           "issue_bytes": 0, "ttl_dirs": 0, "ttl_bytes": 0, "cap_dirs": 0,
           "cap_bytes": 0, "skipped_active": 0, "skipped_in_use": 0,
           "skipped_touched": 0, "failed": 0, "active_probe_ok": True}
    from src.domains.runtime.engine import worktree_guard
    roots: set = set()
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        roots.add(os.path.dirname(issue_dir))
        try:
            snap = worktree_guard._prune_archive_snapshots_stats(issue_dir)
        except Exception as e:
            res["failed"] += 1
            log.warning(f"sweeper archive keep prune failed {issue_dir}: {e}")
            continue
        res["per_issue_dirs"] += snap.get("dirs", 0)
        res["per_issue_bytes"] += snap.get("bytes", 0)
        res["failed"] += snap.get("failed", 0)
    if roots:
        try:
            stats = worktree_guard.archive_recycle_roots(sorted(roots), now=now)
        except Exception as e:
            res["failed"] += 1
            res["active_probe_ok"] = False
            log.warning(f"sweeper archive recycle failed "
                        f"roots={len(roots)}: {e}")
        else:
            res["ttl_dirs"] += stats.get("ttl_dirs", 0)
            res["ttl_bytes"] += stats.get("ttl_bytes", 0)
            res["cap_dirs"] += stats.get("cap_dirs", 0)
            res["cap_bytes"] += stats.get("cap_bytes", 0)
            for key in ("skipped_active", "skipped_in_use", "skipped_touched",
                        "failed"):
                res[key] += stats.get(key, 0)
            res["active_probe_ok"] = bool(
                res["active_probe_ok"] and stats.get("active_probe_ok", True))
    res["issue_dirs"] = res["ttl_dirs"] + res["cap_dirs"]
    res["issue_bytes"] = res["ttl_bytes"] + res["cap_bytes"]
    if res["per_issue_dirs"] or res["per_issue_bytes"]:
        log.info(f"sweeper archive per-issue snapshots pruned "
                 f"{res['per_issue_dirs']} snapshot(s) "
                 f"{res['per_issue_bytes']}B")
    if res["issue_dirs"] or not res["active_probe_ok"] or res["failed"]:
        log.info(f"sweeper archive issue dirs pruned {res['issue_dirs']} "
                 f"dir(s) {res['issue_bytes']}B "
                 f"(ttl={res['ttl_dirs']} capacity={res['cap_dirs']}) "
                 f"skipped_active={res['skipped_active']} "
                 f"skipped_in_use={res['skipped_in_use']} "
                 f"skipped_touched={res['skipped_touched']} "
                 f"failed={res['failed']} "
                 f"active_probe_ok={res['active_probe_ok']}")
    return res


def _archive_retention_counts() -> tuple:
    """``_prune_issue_archive_retention`` 的 dict 结果折算成 (cleaned, failed)。"""
    res = _prune_issue_archive_retention()
    cleaned = int(res.get("per_issue_dirs", 0)) + int(res.get("issue_dirs", 0))
    return cleaned, int(res.get("failed", 0))

def _worker_log_files() -> list[str]:
    files: list[str] = [os.path.join(os.path.dirname(config.LOG_DIR), "worker.log")]
    gl = os.path.expanduser("~/grape-logs")
    try:
        if os.path.isdir(gl):
            files.extend(os.path.join(gl, n) for n in os.listdir(gl) if n.endswith(".log"))
    except OSError:
        pass
    seen = set()
    out = []
    for f in files:
        key = os.path.abspath(f)
        if key in seen:
            continue
        seen.add(key)
        if os.path.dirname(os.path.abspath(f)) == os.path.abspath(config.LOG_DIR):
            continue
        out.append(f)
    return out


def _sweep_worker_logs() -> None:
    from src.kernel.worker_log_rotation import rotate_copytruncate
    for path in _worker_log_files():
        if rotate_copytruncate(path):
            log.info(f"sweeper rotated oversized worker log: {path}")


def sweep_disk_retention_once() -> dict:
    cleaned = failed = 0
    for name, fn in (("bundle", _prune_bundle_retention),
                     ("archive_total", _enforce_archive_repo_total_caps),
                     ("build_cache", _prune_build_cache_retention),
                     ("archive_gc", _archive_gc_retention)):
        try:
            _c, _f = fn()
            cleaned += _c
            failed += _f
        except Exception as e:
            failed += 1
            log.warning(f"sweeper {name} retention failed: {e}")
    try:
        cleaned += _sweep_codearts_task_dirs()
    except Exception as e:
        log.warning(f"sweeper codearts tasks sweep failed: {e}")
    try:
        _oc = _sweep_opencode_state_db()
        cleaned += int(_oc.get("cleaned") or 0)
    except Exception as e:
        log.warning(f"sweeper opencode state.db retention failed: {e}")
    _sweep_worker_logs()
    state = "cleanup_failed" if failed else ""
    try:
        _mark_local_disk_pressure(state)
    except Exception as e:
        log.warning(f"sweeper disk pressure mark failed: {e}")
    if failed:
        log.error(f"sweeper disk retention failed ({failed} item(s)) -> node "
                  f"marked cleanup_failed, claim guard will skip dispatch")
    return {"cleaned": cleaned, "failed": failed, "state": state}


def _sweep_local_disk_once() -> dict:
    try:
        return sweep_disk_retention_once()
    except Exception as e:
        log.warning(f"sweeper local disk retention skipped: {e}")
        return {"cleaned": 0, "failed": 0, "state": ""}


def _flush_deferred_terminal_writes_once() -> dict:
    try:
        from src.domains.runtime.engine.service import flush_deferred_terminal_writes
        stats = flush_deferred_terminal_writes()
    except Exception as e:
        log.warning(f"sweeper terminal-writeback flush failed: {e}")
        return {}
    if stats.get("replayed") or stats.get("blocked"):
        log.info(f"sweeper terminal-writeback: replayed={stats.get('replayed', 0)} "
                 f"blocked={stats.get('blocked', 0)} failed={stats.get('failed', 0)}")
    return stats


_PENDING_RECHECK_SWEEP_LIMIT = _env_int("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", 5)
_PENDING_RECHECK_WINDOW_HOURS = _env_int("GRAPE_PENDING_RECHECK_WINDOW_HOURS", 72)
_PENDING_RECHECK_SCAN_LIMIT = _env_int("GRAPE_PENDING_RECHECK_SCAN_LIMIT", 200)


def sweep_once() -> int:
    cleaned = 0
    try:
        _has_db_tables = True
        try:
            with _sweep_cursor() as c:
                c.execute("SELECT 1 FROM issue_state LIMIT 1")
                c.fetchall()
                _has_db_tables = True
        except Exception:
            _has_db_tables = False

        if _has_db_tables:
            try:
                _rev = _reconverge_terminal_gaps_once()
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += sweep_stuck_events_once()
            except Exception as e:
                log.warning(f"sweeper stuck-event sweep failed: {e}")
            try:
                from src.domains.runtime.engine.sweep_no_session import sweep_claim_without_session_once
                cleaned += sweep_claim_without_session_once()
            except Exception as e:
                log.warning(f"sweeper claim-without-session sweep failed: {e}")
            _flush_deferred_terminal_writes_once()
            try:
                cleaned += sweep_stuck_agent_tasks_once()
            except Exception as e:
                log.warning(f"sweeper stuck-task sweep failed: {e}")
            try:
                from src.domains.runtime.engine.delivery_verify import (
                    recheck_pending_deliveries_once)
                cleaned += recheck_pending_deliveries_once(
                    cursor_factory=_sweep_cursor, commit=_commit,
                    limit=_PENDING_RECHECK_SWEEP_LIMIT,
                    window_hours=_PENDING_RECHECK_WINDOW_HOURS,
                    scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
            except Exception as e:
                log.warning(f"sweeper pending-delivery recheck failed: {e}")
            pass
        try:
            from src.domains.runtime.im.bot_lease import purge_stale_instances
            cleaned += purge_stale_instances(older_than_hours=24)
        except Exception as e:
            log.debug(f"sweeper im-instance purge skipped: {e}")

        cleaned += _sweep_branch_guard_state()
        cleaned += _sweep_im_tables()

        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.engine import repogit
        _tok_cache: dict = {}

        def _tok(key: str) -> str:
            if key not in _tok_cache:
                _tok_cache[key] = _resolve_repo_git_token(key)
            return _tok_cache[key]

        if _has_db_tables:
            from src.domains.runtime.engine import repogit
            active = _active_issue_sessions()
            _task_dirs = _active_task_workdirs()
            for repo_key, issue_id in _done_issues():
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            if repogit.cleanup_issue_worktree(repo_key, agent_type, num,
                                                              token=_tok(repo_key),
                                                              base_branch=_sweep_base_branch(repo_key),
                                                              reason="sweep_done_issue",
                                                              active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {issue_dir}: {e}")
                    for _pr in _issue_pr_numbers(repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="sweep_done_issue", pr_number=_pr,
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {_pr_dir}: {e}")
        ttl = _ZOMBIE_TTL_DAYS * 86400
        for p in _zombie_issue_dirs(ttl):
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    guard_issue_workdir_removal, parse_issue_workdir)
                _zrk, _znum, _zag = parse_issue_workdir(p)
                if not guard_issue_workdir_removal(p, reason="zombie_ttl",
                                                   token=_tok(_zrk),
                                                   skip_if_dirty=True):
                    continue
                shutil.rmtree(p, ignore_errors=True)
                cleaned += 1
                if not os.path.exists(p):
                    _clear_deferred_reset_for_removed_workdir(p)
            except Exception as e:
                log.warning(f"sweeper zombie cleanup failed {p}: {e}")
        session_ttl = _SESSION_DIR_TTL_DAYS * 86400
        session_cleaned = 0
        for p in _stale_session_dirs(session_ttl):
            try:
                shutil.rmtree(p, ignore_errors=True)
                session_cleaned += 1
            except Exception as e:
                log.warning(f"sweeper session dir cleanup failed {p}: {e}")
        if session_cleaned:
            log.info(f"sweeper cleaned {session_cleaned} stale session dir(s)")
            cleaned += session_cleaned
        tmp_cleaned = _sweep_tmp_residuals()
        if tmp_cleaned:
            log.info(f"sweeper cleaned {tmp_cleaned} /tmp residual dir(s)/file(s)")
            cleaned += tmp_cleaned
        ws_cleaned = _sweep_stale_workspace_repos()
        if ws_cleaned:
            log.info(f"sweeper cleaned {ws_cleaned} stale workspace repo dir(s)")
            cleaned += ws_cleaned
        cleaned += int((_sweep_local_disk_once() or {}).get("cleaned") or 0)
        if cleaned:
            log.info(f"sweeper cleaned {cleaned} issue workdir(s)")
        return cleaned
    except Exception as e:
        log.warning(f"sweep_once failed: {e}")
        return 0


def _opencode_staging_roots() -> set:
    bases = set()
    try:
        from src.domains.runtime.engine.session_tmpdir import staging_base
        bases.add(staging_base())
    except Exception as e:
        log.warning(f"sweeper opencode staging root resolve failed: {e}")
    bases.add(os.path.join(tempfile.gettempdir(), "opencode"))
    bases.add("/tmp/opencode")
    return bases


def _active_task_status_sql() -> tuple[str, tuple]:
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    return ",".join("?" for _ in ACTIVE_TASK_STATUSES), tuple(ACTIVE_TASK_STATUSES)


class _ActiveTaskProbe(tuple):

    state: str
    evidence: dict

    def __new__(cls, lookup_ok: bool, ids: set, state: str = "",
                evidence: dict | None = None):
        obj = super().__new__(cls, (bool(lookup_ok), ids))
        obj.state = state
        obj.evidence = dict(evidence or {})
        return obj


_tmp_janitor_last_local_only_notice = 0.0


def _janitor_db_identity(dialect: str) -> str:
    try:
        if dialect == "mysql":
            from src.kernel import db_registry
            name = db_registry.database_of("runtime") or os.environ.get("DEVOPS_DB_NAME", "")
        else:
            from src.kernel import session_manager as _sm
            name = getattr(_sm, "_db_path", "") or _sm.default_db_path()
    except Exception:
        name = ""
    return str(name or "unknown")


def _query_active_task_ids() -> _ActiveTaskProbe:
    ids: set = set()
    try:
        from src.kernel.session_manager import _is_mysql_backend
        dialect = "mysql" if _is_mysql_backend() else "sqlite"
    except Exception:
        dialect = "sqlite"
    evidence = {
        "db_identity": _janitor_db_identity(dialect),
        "table_present": None,
        "dialect": dialect,
    }
    try:
        from src.kernel.bulk_read import reader
        placeholders, statuses = _active_task_status_sql()
        with reader() as c:
            c.execute(f"SELECT id FROM agent_tasks WHERE status IN ({placeholders})", statuses)
            ids = {str(r[0]) for r in c.fetchall() if r and r[0]}
        evidence["table_present"] = True
        state = "local_only" if dialect == "sqlite" else "controller_ok"
        return _ActiveTaskProbe(True, ids, state, evidence)
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            evidence["table_present"] = False
            log.debug("sweeper: agent_tasks table unavailable on this endpoint, "
                      f"marking local_only (not no-active-tasks): evidence={evidence} err={e}")
            return _ActiveTaskProbe(True, ids, "local_only", evidence)
        log.warning(f"sweeper active-task lookup unreachable: evidence={evidence} err={e}")
        return _ActiveTaskProbe(False, set(), "unreachable", evidence)


def _normalize_active_task_probe(probe) -> tuple[str, set, dict]:
    state = getattr(probe, "state", "") or ""
    evidence = dict(getattr(probe, "evidence", {}) or {})
    try:
        lookup_ok, active_ids = probe
    except Exception:
        return "unreachable", set(), evidence
    if state in ("controller_ok", "local_only", "unreachable"):
        return state, active_ids, evidence
    if not lookup_ok:
        return "unreachable", set(), evidence
    if not active_ids:
        return "local_only", active_ids, evidence
    return "controller_ok", active_ids, evidence


def _path_in_protected(real: str, protected: set) -> bool:
    """候选路径（realpath）是否落在受保护路径集合内（含其子路径）。

    固定前缀清理与任务派生残留清理共用同一份保护口径，避免两套判定各自演进。
    """
    if real in protected:
        return True
    return any(real.startswith(base + os.sep) for base in protected)


def _tmp_dir_in_use(path: str, now: float, ttl: int) -> bool:
    """判定目录在 ttl 窗口内是否仍有写入（占用）。

    Issue #7580：目录 mtime 只在增删条目时更新，长时命令持续**追加**日志不会改动
    目录 mtime；只看根目录 mtime 会把仍在写的任务 /tmp 当残留删掉（门禁汇总行丢失）。
    因此连带看子项 mtime，命中任一近期写入即视为占用。扫描设条目上限，未穷尽扫描
    无法证明目录已无写入，保守判为占用；根目录年龄超过兜底 TTL 后允许兜底回收。
    """
    if ttl <= 0:
        return False
    cutoff = float(now) - float(ttl)
    seen = 0
    exhausted = False

    def _mark_incomplete(_err) -> None:
        nonlocal exhausted
        exhausted = True

    try:
        for root, dirs, files in os.walk(path, followlinks=False,
                                          onerror=_mark_incomplete):
            for name in dirs + files:
                seen += 1
                if _TMP_IN_USE_SCAN_LIMIT is not None and seen > _TMP_IN_USE_SCAN_LIMIT:
                    exhausted = True
                    break
                try:
                    if os.lstat(os.path.join(root, name)).st_mtime >= cutoff:
                        return True
                except OSError:
                    exhausted = True
                    break
            if exhausted:
                break
    except OSError:
        exhausted = True
    if not exhausted:
        return False
    try:
        dir_mtime = os.path.getmtime(path)
    except OSError:
        return True
    if _TMP_IN_USE_FALLBACK_TTL_SECONDS is None:
        return True
    return float(now) - dir_mtime < _TMP_IN_USE_FALLBACK_TTL_SECONDS


def _sweep_opencode_tmpdirs(now: float, roots=None, probe=None) -> int:
    import shutil as _shutil
    cleaned = 0
    bases = list(roots) if roots is not None else sorted(_opencode_staging_roots())
    if probe is None:
        probe = _query_active_task_ids()
    _probe_ok, active = probe
    if not _probe_ok:
        log.warning("sweeper opencode: active-task lookup failed, session dirs kept "
                    "this round (fail-closed, flat residuals still cleaned)")
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            for name in os.listdir(base):
                p = os.path.join(base, name)
                try:
                    if now - os.path.getmtime(p) < _TASK_TMPDIR_TTL_SECONDS:
                        continue
                    if os.path.isdir(p) and not os.path.islink(p):
                        if not _probe_ok:
                            continue
                        if name in active:
                            continue
                        if not os.path.isfile(os.path.join(p, _SESSION_DIR_MARKER)):
                            continue
                        if _tmp_dir_in_use(p, now, _TASK_TMPDIR_TTL_SECONDS):
                            continue
                        _shutil.rmtree(p, ignore_errors=True)
                        cleaned += 1
                    elif os.path.isfile(p) or os.path.islink(p):
                        if name not in _OPCODE_FLAT_RESIDUAL_NAMES:
                            continue
                        os.remove(p)
                        cleaned += 1
                except Exception as e:
                    log.warning(f"sweeper opencode residual cleanup failed {p}: {e}")
        except Exception as e:
            log.warning(f"sweeper opencode residual scan failed {base}: {e}")
    return cleaned


def _sweep_tmp_residuals(now: float | None = None, dir_prefixes=None,
                         file_targets=None) -> int:
    import glob as _glob
    import time as _time

    _TMP_TTL_SECONDS = _TMP_JANITOR_TTL_SECONDS
    _now = _time.time() if now is None else float(now)
    cleaned = 0
    # Issue #7580：固定前缀目录只在根 mtime 超 TTL 时才进入候选，但活跃任务可能持续向
    # 其子项追加日志（如全量门禁的 pytest / 后台日志），根 mtime 不再更新 → 执行期被误删。
    # 候选目录若仍有 ttl 内的子项写入即保留，任务结束后下一轮再统一回收。
    _protected = {os.path.realpath(p) for p in _tmp_janitor_protected_paths()}

    def _is_protected(candidate: str) -> bool:
        return _path_in_protected(os.path.realpath(candidate), _protected)

    _cache_home = os.path.expanduser("~/.cache")
    _dir_prefixes = [
        f"{_cache_home}/hermes-iso-*",
        f"{_cache_home}/hermes-sandbox-*",
        f"{_cache_home}/hermes-snap-*",
        "/tmp/hermes-acp-*",
        "/tmp/hermes-iso-*",
        "/tmp/hermes-sandbox-*",
        "/tmp/hermes-snap-*",
        "/tmp/tf-deploy-*",
        "/tmp/tf-sys-xhy*",
        "/tmp/blog-build-*",
        "/tmp/blog-deploy*",
        "/tmp/blog-gen*",
        "/tmp/blog-publish-*",
        "/tmp/pip-unpack-*",
        "/tmp/pip-metadata-*",
        "/tmp/pytest-of-root",
        "/tmp/tirith-install-*",
        "/tmp/scene_sync_zip_*",
    ]
    if dir_prefixes is not None:
        _dir_prefixes = list(dir_prefixes)
    for pattern in _dir_prefixes:
        for path in _glob.glob(pattern):
            try:
                mtime = os.path.getmtime(path)
                if _now - mtime < _TMP_TTL_SECONDS:
                    continue
                if _is_protected(path):
                    continue
                if os.path.isdir(path):
                    if _tmp_dir_in_use(path, _now, _TMP_TTL_SECONDS):
                        continue
                    shutil.rmtree(path, ignore_errors=True)
                    cleaned += 1
                elif os.path.isfile(path):
                    os.remove(path)
                    cleaned += 1
            except Exception:
                pass

    _active_probe = _query_active_task_ids()
    cleaned += _sweep_opencode_tmpdirs(_now, probe=_active_probe)
    cleaned += _sweep_tmp_task_residuals(_now, probe=_active_probe)

    _file_targets = [
        "/tmp/hermes-results",
        "/tmp/tf-state-backup.json",
        "/tmp/inventory_state.json",
        "/tmp/inventory*.json",
        "/tmp/blog-sys-*.tar.gz",
        "/tmp/.*.so",
    ]
    if file_targets is not None:
        _file_targets = list(file_targets)
    for pattern in _file_targets:
        for path in _glob.glob(pattern):
            try:
                if os.path.isdir(path):
                    for f in os.listdir(path):
                        fp = os.path.join(path, f)
                        try:
                            mtime = os.path.getmtime(fp)
                            if _now - mtime < _TMP_TTL_SECONDS:
                                continue
                            if os.path.isfile(fp):
                                os.remove(fp)
                                cleaned += 1
                        except Exception:
                            pass
                elif os.path.isfile(path):
                    mtime = os.path.getmtime(path)
                    if _now - mtime < _TMP_TTL_SECONDS:
                        continue
                    os.remove(path)
                    cleaned += 1
            except Exception:
                pass

    return cleaned

def tmp_janitor_metrics_snapshot() -> dict:
    snap = {
        "tmp_janitor_removed_items_total": int(_tmp_janitor_items_total),
        "tmp_janitor_removed_bytes_total": float(_tmp_janitor_bytes_total),
    }
    # Issue #7146：会话临时根的空间前置探测与既有 /tmp janitor 指标同口径暴露——
    # 回退/高占用/fail-fast 都是 /tmp 水位问题的前兆，巡检在一个 snapshot 里看全。
    from src.domains.runtime.engine.session_tmpdir import (
        session_tmpdir_metrics_snapshot,
    )
    snap.update(session_tmpdir_metrics_snapshot())
    return snap


def _tmp_janitor_match(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in _TMP_JANITOR_PATTERNS)


def _tmp_janitor_protected_paths() -> set:
    protected = set()
    for key in ("TASK_TMPDIR", "SESSION_DIR"):
        value = (os.environ.get(key) or "").strip()
        if value:
            protected.add(os.path.realpath(value))
    try:
        protected.update(os.path.realpath(p) for p in _opencode_staging_roots())
    except Exception:
        pass
    return protected


def _tmp_janitor_size(path: str) -> int:
    try:
        if os.path.islink(path):
            return 0
        if os.path.isfile(path):
            return int(os.lstat(path).st_size)
        total = 0
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += int(os.lstat(os.path.join(root, name)).st_size)
                except OSError:
                    pass
            for name in dirs:
                try:
                    total += int(os.lstat(os.path.join(root, name)).st_size)
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _tmp_janitor_owned_by_active(name: str, active_ids: set) -> bool:
    if not active_ids or not name:
        return False
    if name in active_ids:
        return True
    segments = [seg for seg in re.split(r"[^0-9A-Za-z]+", name) if seg]
    for seg in segments:
        if seg in active_ids:
            return True
        for tid in active_ids:
            if tid and (seg.startswith(tid) or seg.endswith(tid)):
                return True
    for tid in active_ids:
        if tid and (name.startswith(tid) or name.endswith(tid)):
            return True
    return False


def _sweep_tmp_task_residuals(now: float | None = None, roots=None, probe=None) -> int:
    global _tmp_janitor_items_total, _tmp_janitor_bytes_total
    global _tmp_janitor_last_local_only_notice
    if _TMP_JANITOR_MODE == "off" or not _TMP_JANITOR_PATTERNS:
        return 0
    _now = time.time() if now is None else float(now)
    bases = list(roots) if roots is not None else [tempfile.gettempdir()]
    probe = probe if probe is not None else _query_active_task_ids()
    state, active_ids, evidence = _normalize_active_task_probe(probe)
    if state == "unreachable":
        log.warning("tmp janitor: active-task lookup unreachable, skipping this round "
                    f"(fail-closed, no deletion, no TTL raise): evidence={evidence}")
        return 0
    _ttl = _TMP_JANITOR_TTL_SECONDS
    if state == "local_only":
        _degraded_ttl = max(_ttl, 6 * 3600)
        if _now - _tmp_janitor_last_local_only_notice >= max(_degraded_ttl, 1):
            _tmp_janitor_last_local_only_notice = _now
            log.warning(
                "tmp janitor: active-task lookup local only "
                "degraded_reason=worker_local_db_no_controller_rows "
                f"db_identity={evidence.get('db_identity', 'unknown')} "
                f"evidence={evidence}; raising TTL {_ttl}s -> {_degraded_ttl}s")
        _ttl = _degraded_ttl
    elif not active_ids:
        log.info("tmp janitor: controller active-task set empty, no active tasks; "
                 f"TTL kept at {_ttl}s: evidence={evidence}")
    protected = {os.path.realpath(p) for p in _tmp_janitor_protected_paths()}
    items = 0
    freed = 0
    skipped = 0

    def _is_protected(p: str) -> bool:
        return _path_in_protected(os.path.realpath(p), protected)

    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            names = os.listdir(base)
        except OSError as e:
            log.warning(f"tmp janitor: scan failed {base}: {e}")
            continue
        for name in names:
            if items >= _TMP_JANITOR_MAX_ITEMS:
                log.warning(f"tmp janitor: item cap {_TMP_JANITOR_MAX_ITEMS} reached, "
                            f"stop this round")
                break
            if not _tmp_janitor_match(name):
                continue
            p = os.path.join(base, name)
            try:
                if os.path.islink(p):
                    skipped += 1
                    continue
                if _is_protected(p):
                    skipped += 1
                    continue
                if os.path.isdir(p) and _tmp_janitor_owned_by_active(name, active_ids):
                    skipped += 1
                    continue
                if _now - os.path.getmtime(p) < _ttl:
                    continue
                # Issue #7580：任务派生目录（qa*/pr*/verify* 等）根 mtime 可能已超 TTL，
                # 但活跃任务仍向其子项追加日志 → 删除前复用子项占用判定，避免误删活跃目录。
                if os.path.isdir(p) and _tmp_dir_in_use(p, _now, _ttl):
                    skipped += 1
                    continue
                size = _tmp_janitor_size(p)
                if _TMP_JANITOR_MODE == "dry":
                    items += 1
                    freed += size
                    continue
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
                items += 1
                freed += size
            except OSError as e:
                log.warning(f"tmp janitor: cleanup failed {p}: {e}")
    if _TMP_JANITOR_MODE == "dry":
        log.info(f"tmp janitor(dry-run): would remove {items} items, "
                 f"would free {freed} bytes, skipped {skipped}(active/protected)")
        return items
    if items:
        _tmp_janitor_items_total += items
        _tmp_janitor_bytes_total += freed
    log.info(f"tmp janitor: removed {items} items, freed {freed} bytes, "
             f"skipped {skipped}(active/protected)")
    return items


def _sweep_local_tmp_once(now: float | None = None, roots=None) -> int:
    _now = time.time() if now is None else float(now)
    cleaned = 0
    probe = _query_active_task_ids()
    try:
        cleaned += _sweep_opencode_tmpdirs(_now, roots=roots, probe=probe)
    except Exception as e:
        log.warning(f"local sweeper: opencode tmp sweep failed: {e}")
    try:
        cleaned += _sweep_tmp_task_residuals(_now, roots=roots, probe=probe)
    except Exception as e:
        log.warning(f"local sweeper: tmp janitor failed: {e}")
    return cleaned


def _sweep_stale_workspace_repos() -> int:
    import time as _time
    _REPO_TTL = 3 * 86400
    _now = _time.time()
    cleaned = 0

    active_repos = set()
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT DISTINCT repo_key FROM agent_tasks WHERE status IN ('dispatched','running')")
            active_repos = {r[0] for r in c.fetchall()}
    except Exception:
        pass

    workspace = config.WORKSPACE_DIR
    if not os.path.isdir(workspace):
        return 0

    active_ok, active_cwds = _query_active_task_cwds()
    if not active_ok:
        log.warning("sweeper stale workspace sweep deferred: active-task lookup failed "
                    "(fail-closed)")
        return 0

    try:
        for owner in os.listdir(workspace):
            owner_dir = os.path.join(workspace, owner)
            if not os.path.isdir(owner_dir):
                continue
            for repo_name in os.listdir(owner_dir):
                repo_dir = os.path.join(owner_dir, repo_name)
                if not os.path.isdir(repo_dir):
                    continue
                _base_key = f"{owner}/{repo_name}"
                from src.kernel.repo_key import repo_key_candidates
                if any(_rk in active_repos for _rk in repo_key_candidates(_base_key)):
                    continue
                if any(_paths_overlap(repo_dir, cwd) for cwd in active_cwds):
                    continue
                issues_root = os.path.join(repo_dir, "issues")
                has_active_issue = False
                if os.path.isdir(issues_root):
                    for num in os.listdir(issues_root):
                        issue_dir = os.path.join(issues_root, num)
                        if not os.path.isdir(issue_dir):
                            continue
                        try:
                            mtime = os.path.getmtime(issue_dir)
                            if _now - mtime < _REPO_TTL:
                                has_active_issue = True
                                break
                        except Exception:
                            pass
                if has_active_issue:
                    continue
                for subdir in ("project-info", "codebase"):
                    target = os.path.join(repo_dir, subdir)
                    if not os.path.isdir(target):
                        continue
                    try:
                        mtime = os.path.getmtime(target)
                        if _now - mtime < _REPO_TTL:
                            continue
                        shutil.rmtree(target, ignore_errors=True)
                        cleaned += 1
                        log.info(f"sweeper cleaned stale workspace dir: {target}")
                    except Exception as e:
                        log.warning(f"sweeper workspace cleanup failed {target}: {e}")
    except Exception as e:
        log.warning(f"sweeper workspace repo scan failed: {e}")
    return cleaned

_PROC_ORPHAN_MODES = ("on", "dry", "off")


def _proc_orphan_mode() -> str:
    raw = (os.environ.get("SWEEPER_PROC_ORPHAN_MODE") or "on").strip().lower()
    if raw in _PROC_ORPHAN_MODES:
        return raw
    log.warning(f"sweeper: unknown SWEEPER_PROC_ORPHAN_MODE={raw!r}, "
                "falling back to dry (统计但不回收)")
    return "dry"


_PROC_ORPHAN_MODE = _proc_orphan_mode()
_PROC_ORPHAN_MIN_AGE_SECONDS = _env_int("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", 300)
_PROC_ORPHAN_MAX_PER_ROUND = _env_int("SWEEPER_PROC_ORPHAN_MAX_PER_ROUND", 20)

_PROC_ORPHAN_SNAPSHOT = {
    "proc_orphan_removed_total": 0,
    "proc_orphan_kept_total": 0,
    "proc_orphan_escalated_total": 0,
    "proc_orphan_failed_total": 0,
}


def proc_orphan_metrics_snapshot() -> dict:
    return dict(_PROC_ORPHAN_SNAPSHOT)


def _query_active_task_cwds(exclude_task_id: str = "") -> tuple[bool, set]:
    cwds: set = set()
    try:
        from src.kernel.bulk_read import reader
        placeholders, statuses = _active_task_status_sql()
        sql = f"SELECT cwd FROM agent_tasks WHERE status IN ({placeholders})"
        params = list(statuses)
        if exclude_task_id:
            sql += " AND id != ?"
            params.append(str(exclude_task_id))
        with reader() as c:
            c.execute(sql, tuple(params))
            for row in c.fetchall():
                if row and row[0]:
                    cwds.add(os.path.realpath(str(row[0])).rstrip(os.sep))
        return True, cwds
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.warning("sweeper active-task cwd lookup failed (schema lag): %s", e)
        else:
            log.warning(f"sweeper active-task cwd lookup failed: {e}")
        return False, cwds


def _sweep_orphan_processes_once(workspace: str | None = None) -> dict:
    result = _proc_orphan_round(workspace)
    global _PROC_ORPHAN_SNAPSHOT
    _PROC_ORPHAN_SNAPSHOT = {
        "proc_orphan_removed_total": int(result["removed"]),
        "proc_orphan_kept_total": int(result["kept"]),
        "proc_orphan_escalated_total": int(result["escalated"]),
        "proc_orphan_failed_total": int(result["failed"]),
    }
    return result


def _proc_orphan_round(workspace: str | None = None) -> dict:
    result = {"removed": 0, "kept": 0, "escalated": 0, "failed": 0, "deferred": 0,
              "kept_by_reason": {}, "probe_failed": False}

    def _keep(reason: str) -> None:
        result["kept"] += 1
        result["kept_by_reason"][reason] = result["kept_by_reason"].get(reason, 0) + 1

    if _PROC_ORPHAN_MODE == "off":
        return result
    from src.domains.runtime.engine import os_adapter
    if os_adapter.is_windows():
        return result
    root = workspace or config.WORKSPACE_DIR
    if not root or not os.path.isdir(root):
        return result
    probe_ok, active_cwds = _query_active_task_cwds()
    if not probe_ok:
        result["probe_failed"] = True
        log.warning("sweeper proc-orphan: active-task lookup failed, all candidates kept "
                    "this round (fail-closed)")
        return result
    procs = os_adapter.task_workspace_processes(
        root, exclude=os_adapter.ancestor_pids(os.getpid()))
    _snap = None
    _counted: set = set()
    for pid, info in procs.items():
        ppid = info.get("ppid") or 0
        age = info.get("age")
        if ppid > 1 and os_adapter.proc_alive(ppid):
            _keep("parent_alive")
            continue
        if age is not None and age < _PROC_ORPHAN_MIN_AGE_SECONDS:
            _keep("young")
            continue
        if not os_adapter.cmdline_has_task_marker(info.get("cmdline") or ""):
            _keep("no_task_marker")
            continue
        if any(os_adapter.dir_within(info.get("cwd") or "", base) for base in active_cwds):
            _keep("active_task")
            continue
        if result["removed"] >= _PROC_ORPHAN_MAX_PER_ROUND:
            result["deferred"] += 1
            continue
        if _PROC_ORPHAN_MODE == "dry":
            if _snap is None:
                _snap = {q["pid"]: q for q in os_adapter.proc_snapshot()}
            if pid in _counted:
                continue
            _counted_before = set(_counted)
            _seen = set(_counted)
            _stack = [pid]
            _seen.add(pid)
            while _stack:
                _cur = _stack.pop()
                for _q, _qinfo in _snap.items():
                    if _q not in _seen and _qinfo.get("ppid") == _cur:
                        _seen.add(_q)
                        _stack.append(_q)
            _counted |= _seen
            _tree = len(_seen) - len(_counted_before)
            result["removed"] += _tree
            log.info(f"proc-orphan(dry-run): would remove pid={pid} tree~{_tree} "
                     f"cwd={info.get('cwd')} cmdline={(info.get('cmdline') or '')[:120]}")
            continue
        try:
            if _snap is None:
                _snap = {q["pid"]: q for q in os_adapter.proc_snapshot()}
            facts = os_adapter.terminate_process_tree(
                pid, grace_seconds=os_adapter.TERM_GRACE_SECONDS, workspace=info.get("cwd"),
                snapshot=_snap)
        except Exception as e:
            result["failed"] += 1
            log.warning(f"sweeper proc-orphan: terminate failed pid={pid}: {e}")
            continue
        if facts.get("escalated"):
            result["escalated"] += 1
        result["removed"] += len(facts.get("killed") or ())
        result["failed"] += len(facts.get("failed") or ())
    log.info(f"proc-orphan(mode={_PROC_ORPHAN_MODE}): removed {result['removed']} "
             f"kept {result['kept']} escalated {result['escalated']} "
             f"failed {result['failed']} deferred {result['deferred']}")
    return result


async def sweep_loop():
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:merged")
        if not await _aio.to_thread(_lock.acquire):
            try:
                _local = await _aio.to_thread(_sweep_local_tmp_once)
                if _local:
                    log.info(f"sweeper(local): reclaimed {_local} local /tmp entries "
                             f"while another replica holds the merge lock")
            except Exception as e:
                log.warning(f"sweeper(local) tmp sweep failed: {e}")
            try:
                _disk = await _aio.to_thread(_sweep_local_disk_once)
                if _disk.get("cleaned"):
                    log.info(f"sweeper(local): reclaimed "
                             f"{_disk.get('cleaned')} local disk entries while "
                             f"another replica holds the merge lock")
            except Exception as e:
                log.warning(f"sweeper(local) disk retention failed: {e}")
            log.debug("sweeper(merged): 另一副本正在清扫，本轮跳过")
        else:
            _t0 = time.time()
            try:
                _n = await _aio.to_thread(sweep_once)
                _el = time.time() - _t0
                _log_round("merged", _n, _el)
            except Exception as e:
                log.warning(f"sweeper loop error: {e}")
            finally:
                await _aio.to_thread(_lock.release)
        try:
            await _aio.to_thread(_sweep_orphan_processes_once)
        except Exception as e:
            log.warning(f"sweeper(local) proc-orphan sweep failed: {e}")
        await _aio.sleep(_SWEEP_INTERVAL)


def _reconcile_failed_issue_statuses_once() -> dict:
    from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
    with _sweep_cursor() as c:
        return reconcile_failed_issue_statuses(cursor=c)


def _reconverge_terminal_gaps_once() -> dict:
    from src.domains.runtime.engine.service import reconverge_terminal_gaps
    return reconverge_terminal_gaps()


async def sweep_events_loop() -> None:
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:events")
        if not await _aio.to_thread(_lock.acquire):
            log.debug("Event sweeper: 另一副本正在清扫，本轮跳过")
            await _aio.sleep(_SWEEP_INTERVAL)
            continue
        _t0 = time.time()
        try:
            cleaned = 0
            try:
                _rev = await _aio.to_thread(_reconverge_terminal_gaps_once)
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"Event sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += await _aio.to_thread(sweep_stuck_events_once)
            except Exception as e:
                log.warning(f"Event sweeper stuck-event sweep failed: {e}")
            try:
                from src.domains.runtime.engine.service import (
                    audit_sourceless_cascade_compensations as _audit_cascade)
                await _aio.to_thread(_audit_cascade)
            except Exception as e:
                log.warning(f"Event sweeper cascade release check failed: {e}")
            try:
                _rec = await _aio.to_thread(_reconcile_failed_issue_statuses_once)
                cleaned += int((_rec or {}).get("updated") or 0)
            except Exception as e:
                log.warning(f"Event sweeper failed-status reconcile skipped: {e}")
            try:
                from src.domains.runtime.im.bot_lease import purge_stale_instances
                cleaned += await _aio.to_thread(purge_stale_instances, older_than_hours=24)
            except Exception as e:
                log.debug(f"Event sweeper im-instance purge skipped: {e}")

            active = await _aio.to_thread(_active_issue_sessions)
            _task_dirs = await _aio.to_thread(_active_task_workdirs)
            _tok_cache: dict = {}

            async def _tok(key: str) -> str:
                if key not in _tok_cache:
                    _tok_cache[key] = await _aio.to_thread(_resolve_repo_git_token, key)
                return _tok_cache[key]

            for repo_key, issue_id in await _aio.to_thread(_done_issues):
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            _gone = await _aio.to_thread(
                                repogit.cleanup_issue_worktree, repo_key, agent_type, num,
                                token=await _tok(repo_key),
                                base_branch=_sweep_base_branch(repo_key),
                                reason="event_sweep_done_issue",
                                active_workdirs=_task_dirs)
                            if _gone:
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"Event sweeper cleanup failed {issue_dir}: {e}")
                    for _pr in await _aio.to_thread(_issue_pr_numbers, repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            _gone = await _aio.to_thread(
                                repogit.cleanup_issue_worktree,
                                repo_key, agent_type, num,
                                token=await _tok(repo_key),
                                base_branch=_sweep_base_branch(repo_key),
                                reason="event_sweep_done_issue", pr_number=_pr,
                                active_workdirs=_task_dirs)
                            if _gone:
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"Event sweeper cleanup failed {_pr_dir}: {e}")
            if cleaned:
                log.info(f"Event sweeper: cleaned {cleaned} items")
            _log_round("events", cleaned, time.time() - _t0)
        except Exception as e:
            log.warning(f"Event sweeper error: {e}")
        finally:
            await _aio.to_thread(_lock.release)
        await _aio.sleep(_SWEEP_INTERVAL)

async def sweep_tasks_loop() -> None:
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:tasks")
        if not await _aio.to_thread(_lock.acquire):
            log.debug("Task sweeper: 另一副本正在清扫，本轮跳过")
            await _aio.sleep(_SWEEP_INTERVAL)
            continue
        _t0 = time.time()
        try:
            await _aio.to_thread(_flush_deferred_terminal_writes_once)
            cleaned = await _aio.to_thread(sweep_stuck_agent_tasks_once)
            if cleaned:
                log.info(f"Task sweeper: cleaned {cleaned} stuck tasks")
            try:
                from src.domains.runtime.engine.sandbox_orphan_sweep import (
                    sweep_sandbox_orphans_once,
                )
                _orphan = await _aio.to_thread(
                    sweep_sandbox_orphans_once,
                    cursor_factory=_sweep_cursor, commit=_commit)
                if any(_orphan.values()):
                    log.info(f"Task sweeper: orphan reconcile {_orphan}")
                    cleaned += (_orphan.get("task_desync", 0)
                                + _orphan.get("orphan_sandbox", 0))
            except Exception as e:
                log.warning(f"Task sweeper orphan reconcile failed: {e}")
            try:
                from src.domains.runtime.engine.queue_starve import sweep_queue_starved_once
                _starved = await _aio.to_thread(sweep_queue_starved_once,
                                               cursor_factory=_sweep_cursor,
                                               commit=_commit)
                if _starved:
                    log.info(f"Task sweeper: converged {_starved} starved queued task(s)")
                cleaned += _starved
            except Exception as e:
                log.warning(f"Task sweeper starved sweep failed: {e}")
            try:
                from src.domains.runtime.engine.delivery_verify import (
                    recheck_pending_deliveries_once)
                _rc = await _aio.to_thread(
                    recheck_pending_deliveries_once,
                    cursor_factory=_sweep_cursor, commit=_commit,
                    limit=_PENDING_RECHECK_SWEEP_LIMIT,
                    window_hours=_PENDING_RECHECK_WINDOW_HOURS,
                    scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
                if _rc:
                    log.info(f"Task sweeper: resolved {_rc} pending delivery recheck(s)")
            except Exception as e:
                log.warning(f"Task sweeper pending delivery recheck failed: {e}")
            try:
                from src.domains.runtime.engine.waiting_claim import sweep_waiting_claim_once
                _waiting = await _aio.to_thread(sweep_waiting_claim_once,
                                                cursor_factory=_sweep_cursor,
                                                commit=_commit)
                if _waiting:
                    log.info(f"Task sweeper: emitted {_waiting} waiting-claim signal(s)")
            except Exception as e:
                log.warning(f"Task sweeper waiting-claim sweep failed: {e}")
            _log_round("tasks", cleaned, time.time() - _t0)
        except Exception as e:
            log.warning(f"Task sweeper error: {e}")
        finally:
            await _aio.to_thread(_lock.release)
        await _aio.sleep(_SWEEP_INTERVAL)

from dataclasses import dataclass as _dc

@_dc(frozen=True)
class ArtifactScope:
    repo_key: str
    ref: str
    issue_number: object
    token: str = ""
    provider: str = ""

def precheck_issue_artifacts(scope: ArtifactScope, *,
                             targets: list | None = None,
                             scripts: dict | None = None) -> dict:
    from src.domains.runtime.vcs.guard_impact import assess_guard_impact, list_issue_artifacts

    resolved = list(targets) if targets is not None else list_issue_artifacts(
        scope.repo_key, scope.ref, scope.issue_number,
        token=scope.token, provider=scope.provider)
    if not resolved:
        return {"targets": [], "paths": [], "guard_impact": None}

    paths = [t.get("path") if isinstance(t, dict) else str(t) for t in resolved]
    impact = assess_guard_impact(scope.repo_key, scope.ref, paths,
                                 token=scope.token, provider=scope.provider,
                                 scripts=scripts)
    return {"targets": resolved, "paths": paths, "guard_impact": impact}

def clean_issue_artifacts(scope: ArtifactScope, *,
                          targets: list | None = None,
                          scripts: dict | None = None,
                          remover=None) -> dict:
    pre = precheck_issue_artifacts(scope, targets=targets, scripts=scripts)
    paths = pre["paths"]
    if not paths:
        return {"deleted": [], "skipped": []}

    impact = pre.get("guard_impact") or {}
    if impact.get("breaking"):
        log.warning(f"artifact cleanup skipped: guard scripts reference target paths "
                    f"repo={scope.repo_key} ref={scope.ref} issue={scope.issue_number} "
                    f"scripts={impact.get('scripts')}")
        return {"deleted": [], "skipped": paths, "guard_impact": impact}
    if remover is None:
        log.warning(f"artifact cleanup skipped: no remover injected "
                    f"repo={scope.repo_key} ref={scope.ref} issue={scope.issue_number}")
        return {"deleted": [], "skipped": paths, "noop": True}
    try:
        remover(pre["targets"])
    except Exception as e:
        log.warning(f"artifact cleanup remover failed repo={scope.repo_key}: {e}")
        return {"deleted": [], "skipped": paths, "error": str(e)[:200]}
    return {"deleted": paths, "skipped": []}

from dataclasses import dataclass

from datetime import datetime, timedelta, timezone

def _sweep_im_tables() -> int:
    cleaned = 0
    specs = (
        ("grape_t_channel_inbound_dedup", "created_at", 24),
        ("grape_t_channel_inbound_message", "created_at", 24),
        ("grape_t_channel_outbound_card", "created_at", 24 * 7),
    )
    now = datetime.now(timezone.utc)
    try:
        from src.kernel.session_manager import db, db_lock
        for table, col, hours in specs:
            try:
                cutoff = (now - timedelta(hours=int(hours))).strftime("%Y-%m-%d %H:%M:%S")
                with _sweep_mgmt_cursor() as c:
                    c.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
                    n = c.rowcount or 0
                    _commit()
                cleaned += n
                if n:
                    log.info(f"sweeper: purged {n} rows from {table} (older than {hours}h)")
            except Exception as e:
                from src.kernel.db_errors import missing_schema
                if missing_schema(e):
                    log.debug(f"sweeper im-table purge skipped ({table}, no local table): {e}")
                else:
                    log.warning(f"sweeper im-table purge failed ({table}): {e}")
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"sweeper im-table purge skipped (no local tables): {e}")
        else:
            log.warning(f"sweeper im-table purge failed: {e}")
    return cleaned

def _sweep_branch_guard_state() -> int:
    try:
        from src.domains.runtime.engine.branch_guard import prune_guard_state
        return prune_guard_state()
    except Exception as e:
        log.debug(f"sweeper branch-guard prune skipped: {e}")
        return 0

def _has_issue_state_tables() -> bool:
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT 1 FROM issue_state LIMIT 1")
            c.fetchall()
            return True
    except Exception:
        return False

def sweep_events_once() -> int:
    cleaned = 0
    try:
        _has_db_tables = _has_issue_state_tables()
        if _has_db_tables:
            try:
                _rev = _reconverge_terminal_gaps_once()
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += sweep_stuck_events_once()
            except Exception as e:
                log.warning(f"sweeper stuck-event sweep failed: {e}")
        try:
            from src.domains.runtime.im.bot_lease import purge_stale_instances
            cleaned += purge_stale_instances(older_than_hours=24)
        except Exception as e:
            log.debug(f"sweeper im-instance purge skipped: {e}")
        cleaned += _sweep_branch_guard_state()
        cleaned += _sweep_im_tables()

        from src.domains.runtime.engine import repogit
        if _has_db_tables:
            active = _active_issue_sessions()
            _task_dirs = _active_task_workdirs()
            _tok_cache: dict = {}

            def _tok(key: str) -> str:
                if key not in _tok_cache:
                    _tok_cache[key] = _resolve_repo_git_token(key)
                return _tok_cache[key]

            for repo_key, issue_id in _done_issues():
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="event_sweep_done_issue",
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {issue_dir}: {e}")
                    for _pr in _issue_pr_numbers(repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="event_sweep_done_issue", pr_number=_pr,
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {_pr_dir}: {e}")
        ttl = _ZOMBIE_TTL_DAYS * 86400
        for p in _zombie_issue_dirs(ttl):
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    guard_issue_workdir_removal, parse_issue_workdir)
                _zrk, _znum, _zag = parse_issue_workdir(p)
                if not guard_issue_workdir_removal(p, reason="zombie_ttl",
                                                   token=_resolve_repo_git_token(_zrk),
                                                   skip_if_dirty=True):
                    continue
                shutil.rmtree(p, ignore_errors=True)
                cleaned += 1
                if not os.path.exists(p):
                    _clear_deferred_reset_for_removed_workdir(p)
            except Exception as e:
                log.warning(f"sweeper zombie cleanup failed {p}: {e}")
        session_ttl = _SESSION_DIR_TTL_DAYS * 86400
        session_cleaned = 0
        for p in _stale_session_dirs(session_ttl):
            try:
                shutil.rmtree(p, ignore_errors=True)
                session_cleaned += 1
            except Exception as e:
                log.warning(f"sweeper session dir cleanup failed {p}: {e}")
        if session_cleaned:
            log.info(f"sweeper cleaned {session_cleaned} stale session dir(s)")
            cleaned += session_cleaned
        tmp_cleaned = _sweep_tmp_residuals()
        if tmp_cleaned:
            log.info(f"sweeper cleaned {tmp_cleaned} /tmp residual dir(s)/file(s)")
            cleaned += tmp_cleaned
        ws_cleaned = _sweep_stale_workspace_repos()
        if ws_cleaned:
            log.info(f"sweeper cleaned {ws_cleaned} stale workspace repo dir(s)")
            cleaned += ws_cleaned
        if cleaned:
            log.info(f"event sweeper cleaned {cleaned} item(s)")
        return cleaned
    except Exception as e:
        log.warning(f"sweep_events_once failed: {e}")
        return 0

def sweep_tasks_once() -> int:
    cleaned = 0
    _flush_deferred_terminal_writes_once()
    try:
        cleaned += sweep_stuck_agent_tasks_once()
    except Exception as e:
        log.warning(f"sweeper stuck-task sweep failed: {e}")
    try:
        from src.domains.runtime.engine.queue_starve import sweep_queue_starved_once
        cleaned += sweep_queue_starved_once(cursor_factory=_sweep_cursor, commit=_commit)
    except Exception as e:
        log.warning(f"sweeper starved-task sweep failed: {e}")
    try:
        from src.domains.runtime.engine.delivery_verify import (
            recheck_pending_deliveries_once)
        cleaned += recheck_pending_deliveries_once(
            cursor_factory=_sweep_cursor, commit=_commit,
            limit=_PENDING_RECHECK_SWEEP_LIMIT,
            window_hours=_PENDING_RECHECK_WINDOW_HOURS,
            scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
    except Exception as e:
        log.warning(f"sweeper pending delivery recheck failed: {e}")
    try:
        from src.domains.runtime.engine.waiting_claim import sweep_waiting_claim_once
        _waiting = sweep_waiting_claim_once(cursor_factory=_sweep_cursor, commit=_commit)
        if _waiting:
            log.info(f"sweeper emitted {_waiting} waiting-claim signal(s)")
    except Exception as e:
        log.warning(f"sweeper waiting-claim sweep failed: {e}")
    return cleaned
