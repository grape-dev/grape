from __future__ import annotations

import sqlite3, json, threading, os, time, shutil
from datetime import datetime
from pathlib import Path
from src.kernel.config import log
from src.kernel.db_health import is_sqlite_conn, wrap_with_health_tracking
from src.kernel.issue_ident import native_issue_number
from src.kernel.time_utils import normalize_event_time
from src.kernel.ports import _base as _ports_base
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import engines as _engines
from src.kernel.ports import im as _im
from src.kernel.ports import tokens as _tokens

_DDL_ALIASES = {
    "REPO_IM_GROUP_BINDING_TABLE_SQL": (_im, "repo_im_binding_ddl"),
    "UNIFIED_USER_MAPPING_TABLE_SQL": (_accounts, "unified_user_mapping_ddl"),
}


def default_db_path() -> str:
    env_path = os.environ.get("DEVOPS_DB_PATH")
    if env_path:
        return env_path
    return str(Path(__file__).resolve().parents[2] / "data" / "sessions.db")


def __getattr__(name: str):
    alias = _DDL_ALIASES.get(name)
    if alias is not None:
        port, symbol = alias
        return getattr(port, symbol)()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_db_path = default_db_path()
from src.kernel.db_lock_metrics import (
    TrackedRLock,
    start_watchdog as _start_db_lock_watchdog,
)

db_lock = TrackedRLock(bound_in_request=True)

try:
    _start_db_lock_watchdog()
except Exception:
    pass


def _is_mysql_backend() -> bool:
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend() == "mysql"
    except Exception:
        env = os.environ.get("DEVOPS_DB_BACKEND", "").lower()
        return env in ("mysql", "rds", "1", "true")


def _backup_db(path: str, tag: str = "") -> str:
    if _is_mysql_backend():
        return ""
    try:
        if not os.path.exists(path):
            return ""
        backup_dir = os.path.join(os.path.dirname(path), "backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{os.path.basename(path)}{('_' + tag) if tag else ''}.{stamp}.bak"
        dest = os.path.join(backup_dir, name)
        if not os.path.exists(dest):
            shutil.copy2(path, dest)
            log.info(f"DB backed up: {path} -> {dest}")
        prune_db_backups(path)
        return dest
    except Exception as e:
        log.warning(f"DB backup failed: {e}")
        return ""


def prune_db_backups(path: str, keep: int | None = None) -> int:
    if _is_mysql_backend():
        return 0
    keep = int(os.environ.get("DB_BACKUP_KEEP", "5")) if keep is None else int(keep)
    try:
        backup_dir = os.path.join(os.path.dirname(path), "backups")
        if not os.path.isdir(backup_dir):
            return 0
        base = os.path.basename(path)
        rows = []
        for f in os.listdir(backup_dir):
            if f.startswith(base + ".") and f.endswith(".bak"):
                fp = os.path.join(backup_dir, f)
                try:
                    rows.append((os.path.getmtime(fp), fp))
                except Exception:
                    continue
        rows.sort(key=lambda r: r[0], reverse=True)
        removed = 0
        for _, fp in rows[keep:]:
            try:
                os.remove(fp)
                removed += 1
            except Exception:
                pass
        if removed:
            log.info(f"Pruned {removed} old DB backups (keep {keep}) in {backup_dir}")
        return removed
    except Exception as e:
        log.warning(f"prune_db_backups failed: {e}")
        return 0


def _sqlite_journal_mode() -> str:
    mode = (os.environ.get("DEVOPS_DB_JOURNAL_MODE") or "").strip().lower()
    if mode:
        log.info("SQLite journal_mode override via DEVOPS_DB_JOURNAL_MODE=%s", mode)
        return mode
    return "wal"


def _build_sqlite_db(path: str):
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        conn.execute(f"PRAGMA journal_mode={_sqlite_journal_mode()}")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception as e:
        log.warning(f"SQLite pragma setup failed: {e}")
    try:
        from src.kernel.db import schema_mode_enabled, SchemaSQLiteDB
        if schema_mode_enabled():
            conn = SchemaSQLiteDB(conn)
    except Exception as e:
        log.warning(f"Schema mode wrap failed (fallback to plain sqlite): {e}")
    return conn




class _LazyDB:

    __slots__ = ("_real", "_lock", "_building")

    def __init__(self) -> None:
        object.__setattr__(self, "_real", None)
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_building", False)

    def _build(self):
        if _is_mysql_backend():
            from src.kernel.mysql_compat import MySQLCompatDB, mysql_config
            real = MySQLCompatDB(**mysql_config())
            log.info(
                "DB backend: MySQL RDS (%s:%s/%s)",
                mysql_config()["host"], mysql_config()["port"], mysql_config()["database"],
            )
            return real

        path = os.environ.get(
            "DEVOPS_DB_PATH",
            os.path.join(os.path.dirname(__file__), "..", "..", "data/sessions.db"),
        )
        path = os.path.abspath(path)
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except Exception:
                pass
        return wrap_with_health_tracking(lambda: _build_sqlite_db(path), path)

    def get(self):
        real = object.__getattribute__(self, "_real")
        if real is not None:
            return real
        lock = object.__getattribute__(self, "_lock")
        with lock:
            real = object.__getattribute__(self, "_real")
            if real is None:
                real = self._build()
                object.__setattr__(self, "_real", real)
        return real

    @property
    def raw(self):
        return self.get()

    def __getattr__(self, name: str):
        return getattr(self.get(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self.get(), name, value)

    def __repr__(self) -> str:
        real = object.__getattribute__(self, "_real")
        state = "connected" if real is not None else "not-yet-connected"
        return f"<LazyDB {state}>"


@is_sqlite_conn.register(_LazyDB)
def _is_lazy_sqlite(conn: _LazyDB) -> bool:
    return is_sqlite_conn(conn.raw)


db = _LazyDB()


def new_sqlite_connection():
    if _is_mysql_backend():
        return None
    path = os.path.abspath(os.environ.get("DEVOPS_DB_PATH", default_db_path()))
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            pass
    return _build_sqlite_db(path)


def _build_mysql_readonly_connection():
    import pymysql
    from src.kernel.mysql_compat import _dedicated_connect_params, mysql_config
    conn = pymysql.connect(**_dedicated_connect_params(mysql_config()))
    try:
        conn.cursor().execute("SET SESSION TRANSACTION READ ONLY")
    except Exception:
        conn.close()
        raise
    return conn


def new_readonly_connection():
    if _is_mysql_backend():
        return _build_mysql_readonly_connection()
    path = os.path.abspath(os.environ.get("DEVOPS_DB_PATH", default_db_path()))
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
    except Exception as e:
        log.warning(f"readonly sqlite pragma failed: {e}")
    return conn


def reset_db_connection() -> None:
    lock = object.__getattribute__(db, "_lock")
    with lock:
        real = object.__getattribute__(db, "_real")
        object.__setattr__(db, "_real", None)
    if real is not None:
        try:
            real.close()
        except Exception:
            pass


def db_connection_state() -> str:
    return "connected" if object.__getattribute__(db, "_real") is not None else "not-yet-connected"
try:
    from src.kernel import db_registry as _dbreg
    _proc_dom = _dbreg.current_domain() if _dbreg.lib_enabled() else None
except Exception:
    _proc_dom = None

_schema_bootstrapped = False


def _ensure_distributed_locks_schema() -> None:
    """启动自检兜底：守卫依赖的 distributed_locks / branch_guard_state 在 worker 本地库也必须存在。

    Issue  / ：worker 独立进程不跑域迁移，存量库盖章后老轨也不再建这些表 ——
    守卫抢锁/读写状态时 `no such table` 后只能 fail-closed。这里复用 runtime 域的唯一
    ensure/verify（DDL 单一来源），DDL 落在调用方本地库；失败只记 ERROR + 修复指引，
    由 worker 启动自检主体阻断启动。
    """
    try:
        state = _im.ensure_distributed_locks_schema(db)
        log.info(f"schema self-check: distributed_locks {state}")
    except Exception as e:
        hint = ""
        try:
            hint = _im.distributed_locks_repair_hint()
        except Exception:
            hint = "请重装/升级 worker 发行包后重试"
        log.error(
            "schema self-check: distributed_locks / branch_guard_state 未就位"
            f"（{e.__class__.__name__}: {e}）；分支守卫的租约/漂移校验将 fail-closed 阻断推送，"
            f"{hint}")


def _bootstrap_domain_schema(*_hook_args) -> None:
    global _schema_bootstrapped
    if _schema_bootstrapped:
        return
    if not (_im.is_bound() and _accounts.is_bound()):
        return
    if _proc_dom in (None, "", "runtime"):
        _im.ensure_chat_session_schema(db)
        _im.ensure_repo_im_binding_schema(db)
        _ensure_distributed_locks_schema()
    if _proc_dom in (None, "", "mgmt"):
        _accounts.ensure_user_mapping_schema(db)
    db.commit()
    _schema_bootstrapped = True


_ports_base.on_bind(_bootstrap_domain_schema)
_bootstrap_domain_schema()

MAX_HISTORY = 100


def get_or_create_session(repo_key, source, repository, backend=""):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    row = _im.read_one_any("chat_session_by_repo", (repo_key,))
    if row:
        sid, hist_json, bsid, status = row
        history = []
        if hist_json:
            try:
                history = json.loads(hist_json)
            except json.JSONDecodeError:
                log.warning(f"session {sid} event_history corrupted (len={len(hist_json)}), resetting to []")
                _im.exec_any("chat_session_history_reset", ("[]", sid))
        if status == "failed":
            _im.exec_any("chat_session_set_status", ("idle", sid))
        return sid, history, bsid or "", "", False
    sid = f"sess-{repo_key}-{int(time.time()*1000000)}"
    now = datetime.now().isoformat()
    _im.exec_any("chat_session_insert",
                 (sid, repo_key, source, repository, "idle", "[]", now, now))
    return sid, [], "", "", True


def update_session(sid, history, status, oc_session_id=None, backend=""):
    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]
    if oc_session_id:
        _im.exec_any("chat_session_update_state",
                     (json.dumps(history), status, oc_session_id,
                      datetime.now().isoformat(), sid))
    else:
        _im.exec_any("chat_session_update_state_noreid",
                     (json.dumps(history), status, datetime.now().isoformat(), sid))


def dump_history_to_file(repo_key: str, history: list, account: str = ""):
    from src.kernel.config import WORKSPACE_DIR
    from src.kernel.repo_key import parse_repo_key
    clean = []
    for r in history:
        entry = {k: v for k, v in r.items() if k != "oc_session_id"}
        clean.append(entry)
    _provider, _owner, _repo = parse_repo_key(repo_key)
    repo_name = f"{_owner}_{_repo}" if _owner and _repo else repo_key.replace("gitcode:", "").replace("github:", "").replace("/", "_")
    account_dir = account or "default"
    hist_dir = os.path.join(WORKSPACE_DIR, "history", account_dir, _provider or "gitcode", repo_name)
    try:
        os.makedirs(hist_dir, exist_ok=True)
        remaining = clean[:]
        chunk_idx = 0
        while remaining:
            chunk = remaining[-10:]
            remaining = remaining[:-10]
            fname = "session_history.json" if chunk_idx == 0 else f"session_history_{chunk_idx}.json"
            with open(os.path.join(hist_dir, fname), "w", encoding="utf-8") as f:
                json.dump(chunk, f, indent=2, ensure_ascii=False)
            chunk_idx += 1
        for fname in os.listdir(hist_dir):
            if fname.startswith("session_history_") and fname.endswith(".json"):
                idx = fname.replace("session_history_", "").replace(".json", "")
                if idx.isdigit() and int(idx) >= chunk_idx:
                    os.remove(os.path.join(hist_dir, fname))
    except Exception as e:
        log.warning(f"Failed to dump history: {e}")


def get_history_file_list(repo_key: str, account: str = "") -> list[str]:
    from src.kernel.config import WORKSPACE_DIR
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _repo = parse_repo_key(repo_key)
    repo_name = f"{_owner}_{_repo}" if _owner and _repo else repo_key.replace("gitcode:", "").replace("github:", "").replace("/", "_")
    account_dir = account or "default"
    hist_dir = os.path.join(WORKSPACE_DIR, "history", account_dir, _provider or "gitcode", repo_name)
    files = []
    try:
        if os.path.isdir(hist_dir):
            for f in sorted(os.listdir(hist_dir), reverse=True):
                if f.endswith(".json"):
                    files.append(os.path.join(hist_dir, f))
    except Exception:
        pass
    return files or []


def _u2m_conn():
    try:
        from src.kernel import db_registry
        if db_registry.uses_own_dsn("mgmt") and db_registry.current_domain() != "mgmt":
            return None
    except Exception:
        pass
    return db


def _u2m_call(fn, *args, **kwargs):
    _conn = _u2m_conn()
    if _conn is None:
        return fn(*args, **kwargs)
    with db_lock:
        return fn(*args, conn=_conn, **kwargs)


def get_feishu_open_id(gitcode_user, app_id=""):
    if not gitcode_user:
        return None
    return _u2m_call(_accounts.resolve_feishu_open_id, gitcode_user, app_id)


def bind_feishu_identity(user_id, open_id, feishu_name="", app_id=""):
    if not user_id:
        return False
    _args = (user_id, open_id, feishu_name, app_id, datetime.now().isoformat())
    _conn = _u2m_conn()
    if _conn is None:
        _accounts.bind_feishu_mapping_row(*_args)
        return True
    with db_lock:
        _accounts.bind_feishu_mapping_row(*_args, conn=_conn)
        db.commit()
        return True


def update_unified_user_info(gitcode_user, open_id="", feishu_name="", gitcode_nickname="", app_id=""):
    user_id = 0
    try:
        row = _u2m_call(_accounts.account_auth_row, gitcode_user) if gitcode_user else None
        if row:
            user_id = row[0]
            if not gitcode_nickname:
                gitcode_nickname = row[1] or ""
    except Exception as exc:
        log.debug(f"account lookup for {gitcode_user} skipped: {exc}")

    if not gitcode_user:
        return False
    _args = (gitcode_user, open_id, feishu_name, gitcode_nickname, app_id, user_id,
             datetime.now().isoformat())
    _conn = _u2m_conn()
    if _conn is None:
        _res = _accounts.sync_user_mapping(*_args)
    else:
        with db_lock:
            _res = _accounts.sync_user_mapping(*_args, conn=_conn)
            db.commit()
    if _res.get("action") == "skipped":
        log.info(f"update_unified_user_info: skip mapping for {gitcode_user} (no grape_accounts record)")
        return False
    return True


def set_feishu_open_id(repo_key, gitcode_user, open_id, feishu_name="", gitcode_nickname=""):
    return update_unified_user_info(gitcode_user, open_id=open_id, feishu_name=feishu_name,
                                    gitcode_nickname=gitcode_nickname)


def get_feishu_mapping(repo_key):
    rows = _u2m_call(_accounts.list_user_mappings)
    return {row[0] or row[1]: {"open_id": row[2], "name": row[3], "gitcode_nickname": row[4] or ""} for row in rows}


def get_feishu_group_name_map(repo_key):
    return {row[0]: row[1] for row in _u2m_call(_accounts.list_feishu_name_open_id_pairs)}


def get_auto_impl_enabled(repo_key):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    row = _im.read_one_any("repo_im_auto_impl", (repo_key,))
    return bool(row[0]) if row else False


def set_auto_impl_enabled(repo_key, enabled):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    _im.exec_any("repo_im_set_auto_impl", (int(enabled), repo_key))


def get_notify_enabled(repo_key):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    row = _im.read_one_any("repo_im_notify", (repo_key,))
    return bool(row[0]) if row and row[0] is not None else False


def set_notify_enabled(repo_key, enabled):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    _im.exec_any("repo_im_set_notify", (int(enabled), repo_key))



def upsert_repo_im_binding(chat_id: str, repo_key: str, source: str,
                           bind_by: str, app_id: str):
    _im.upsert_repo_im_binding(chat_id, repo_key, source, bind_by, app_id)


def _is_constraint_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return 'integrity' in msg or 'constraint' in msg or 'duplicate' in msg or '1062' in str(exc)



def _is_unique_key_violation(exc: Exception) -> bool:
    msg = str(exc)
    return "1062" in msg or "Duplicate" in msg or "UNIQUE" in msg


class ConversationDuplicateUnresolved(RuntimeError):

    code = "conversation_create_conflict"

    def __init__(self, message: str = "", *, user_id: int = 0, repo_key: str = "",
                 issue_number=0, conv_type: str = "", retryable: bool = True):
        super().__init__(message or "conversation duplicate unresolved")
        self.user_id = user_id
        self.repo_key = repo_key
        self.issue_number = issue_number
        self.conv_type = conv_type
        self.retryable = retryable


def _conv_row_to_dict(r) -> dict:
    return {
        "id": r[0], "user_id": r[1],
        "agent_session_id": r[2] or "", "runtime_session_id": r[3] or "",
        "user_gitcode_token": r[4] or "", "repo_key": r[5] or "",
        "im_channel_id": r[6], "title": r[7], "status": r[8],
        "created_at": normalize_event_time(r[9]),
        "updated_at": normalize_event_time(r[10]),
        "conv_type": r[11] or "general", "issue_number": r[12] or 0,
        "deleted_at": normalize_event_time(r[13]), "deleted_by": r[14] or "",
    }


def get_conversation_by_repo_issue_type(user_id: int, repo_key: str = "",
                                        issue_number=0, conv_type: str = "task") -> dict | None:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key) if repo_key else ""
    if not rk:
        return None
    row = _im.read_one_any(
        "conversation_by_repo_issue_type",
        (user_id, rk, native_issue_number(issue_number or 0), conv_type or "task"))
    return _conv_row_to_dict(row) if row else None


def _create_general_after_duplicate(exc: Exception, insert, *, user_id: int,
                                    repo_key: str, issue_number, conv_type: str) -> str:
    """Issue #6660：general 会话撞唯一键 → 结构化事件 + 新 cid 有界重试 → 可恢复错误。

    重试换的是 cid，也就是唯一可能变的那个键：能过说明冲突与业务键无关（主键/瞬时
    并发），过不去说明库上仍是旧的四列全列唯一索引（迁移 010 未执行），general 会话
    必然撞键——此时显式失败，绝不复用旧会话（：general 每次新建都是新窗口）。
    """
    import uuid
    from src.kernel import chat_conv_index_metrics as _dup_metrics

    log.error(
        f"[chat_conversation_duplicate] general conversation hit unique key "
        f"(user_id={user_id}, repo_key={repo_key}, issue_number={issue_number}, "
        f"retry=1): {str(exc)[:200]}")
    try:
        new_cid = str(uuid.uuid4())
        insert(new_cid)
    except Exception as again:
        if not _is_unique_key_violation(again):
            raise
        _dup_metrics.observe_duplicate(conv_type, "unresolved")
        raise ConversationDuplicateUnresolved(
            f"general conversation must not be deduplicated "
            f"(user_id={user_id}, repo_key={repo_key}, "
            f"issue_number={issue_number}, conv_type={conv_type})",
            user_id=user_id, repo_key=repo_key,
            issue_number=issue_number, conv_type=conv_type) from again
    _dup_metrics.observe_duplicate(conv_type, "recovered")
    return new_cid


def create_conversation(user_id: int, repo_key: str = "", im_channel_id: str = "", title: str = "",
                        user_gitcode_token: str = "", agent_session_id: str = "",
                        conv_type: str = "general", issue_number: int = 0) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    import uuid

    _conv_type = conv_type or "general"
    _issue_no = issue_number or 0
    try:
        _is_task_conv = _conv_type == "task" and int(_issue_no) > 0
    except (TypeError, ValueError):
        _is_task_conv = False

    def _insert(_cid: str) -> None:
        _im.exec_any("conversation_insert",
                     (_cid, user_id, agent_session_id, "", repo_key, im_channel_id, title,
                      user_gitcode_token, _conv_type, _issue_no))

    cid = str(uuid.uuid4())
    try:
        _insert(cid)
        return cid
    except Exception as exc:
        if not _is_unique_key_violation(exc):
            raise
        _want = native_issue_number(_issue_no)
        if not _is_task_conv:
            raise ConversationDuplicateUnresolved(
                f"general conversation must not be deduplicated "
                f"(user_id={user_id}, repo_key={repo_key}, "
                f"issue_number={_want}, conv_type={_conv_type})",
                user_id=user_id, repo_key=repo_key,
                issue_number=_want, conv_type=_conv_type)
        row = _im.read_one_any(
            "conversation_by_repo_issue_type", (user_id, repo_key, _want, _conv_type))
        if row:
            return str(row[0])
        raise ConversationDuplicateUnresolved(
            f"duplicate conversation not found by key "
            f"(user_id={user_id}, repo_key={repo_key}, "
            f"issue_number={_want}, conv_type={_conv_type})",
            user_id=user_id, repo_key=repo_key,
            issue_number=_want, conv_type=_conv_type)


def get_user_conversations(user_id: int, repo_key: str = "", limit: int = 20) -> list[dict]:
    from src.kernel.repo_key import to_repo_key
    if repo_key:
        repo_key = to_repo_key(repo_key)
    if repo_key:
        rows = _im.read_all_any("conversations_by_user_repo", (user_id, repo_key, limit))
    else:
        rows = _im.read_all_any("conversations_by_user", (user_id, limit))
    return [_conv_row_to_dict(r) for r in rows]


def get_conversation(conv_id: str) -> dict | None:
    row = _im.read_one_any("conversation_by_id", (conv_id,))
    return _conv_row_to_dict(row) if row else None


def conversation_issue_id(conv) -> str:
    data = conv or {}
    return str(data.get("issue_number") or data.get("issue_id") or "")


def get_conversation_by_im(im_channel_id: str, user_id: str = "") -> dict | None:
    if str(user_id or "") not in ("", "0"):
        row = _im.read_one_any("conversation_by_im_user", (im_channel_id, user_id))
    else:
        row = _im.read_one_any("conversation_by_im", (im_channel_id,))
    if not row:
        return None
    return _conv_row_to_dict(row)


def update_conversation(conv_id: str, **kwargs):
    _im.update_conversation_fields(conv_id, kwargs)


def touch_conversation(conv_id: str):
    _im.exec_any("conversation_touch", (conv_id,))


def mark_task_processing_by_conversation(conv_id: str):
    if not conv_id:
        return
    from src.kernel.repo_key import to_repo_key
    row = _im.read_one_any("conversation_brief", (conv_id,))
    if not row or row[2] != "task" or not row[3]:
        return
    conv_user_id, repo_key, _ct, issue_number = row
    _im.mark_issue_processing(conv_id, conv_user_id, to_repo_key(repo_key), issue_number)


def join_feishu_chat(chat_id: str, conv_id: str, user_id: "int | str") -> bool:
    ok = _im.join_feishu_chat(chat_id, conv_id, user_id)
    if not ok:
        log.warning(
            f"join_feishu_chat deny: conv={conv_id[:40] if conv_id else ''} "
            f"uid={user_id} chat={chat_id[:20] if chat_id else ''}"
        )
    return ok



GEN_STATUS_RUNNING = 1
GEN_STATUS_DONE = 2
GEN_STATUS_FAILED = 3
GEN_STATUS_STOPPED = 4


def add_message(conversation_id: str, role: str, content: str, task_id: str = "", generate_status: int = None,
                plugins=None, structured_result=None) -> int:
    # chat_messages 归运行域：写原语返回自增主键（任意拓扑，两条插入分支保持在 owner 域）
    # ：plugins 记录本条消息实际携带插件（JSON 字符串数组）
    return _im.append_chat_message(conversation_id, role, content, task_id, generate_status,
                                   plugins, structured_result)


def _parse_structured_result(raw) -> dict | None:
    if not raw:
        return None
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def _parse_plugins(raw) -> list:
    if not raw:
        return []
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
        return [str(x) for x in val if isinstance(x, str) and x.strip()] if isinstance(val, list) else []
    except Exception:
        return []


def _row_to_msg(r) -> dict:
    columns = _im.CHAT_MESSAGE_COLUMNS
    values = dict(zip(columns, r))
    return {"id": values.get("id"), "conversation_id": values.get("conversation_id"),
            "role": values.get("role"), "content": values.get("content"),
            "created_at": normalize_event_time(values.get("created_at")),
            "task_id": values.get("task_id") or "",
            "generate_status": values.get("generate_status"),
            "deleted": int(values.get("deleted") or 0),
            "plugins": _parse_plugins(values.get("plugins")),
            "structured_result": _parse_structured_result(values.get("structured_result"))}


def get_message(msg_id: int) -> dict | None:
    row = _im.read_one_any("message_by_id", (msg_id,))
    return _row_to_msg(row) if row else None


def recall_message(msg_id: int) -> bool:
    return _im.exec_any("message_recall", (msg_id,)) > 0


def recall_agent_replies_by_task(task_id: str) -> int:
    if not task_id:
        return 0
    return _im.exec_any("message_recall_by_task", (task_id,))


def is_task_recalled(task_id: str) -> bool:
    if not task_id:
        return False
    row = _im.read_one_any("message_user_deleted", (task_id,))
    return bool(row and row[0])


def is_task_stopped(task_id: str) -> bool:
    if not task_id:
        return False
    row = _im.read_one_any("message_user_state", (task_id,))
    return bool(row and int(row[1] or 0) == GEN_STATUS_STOPPED)


def get_task_stop_state(task_id: str) -> tuple[bool, bool]:
    if not task_id:
        return (False, False)
    row = _im.read_one_any("message_user_state", (task_id,))
    if not row:
        return (False, False)
    return (bool(row[0]), int(row[1] or 0) == GEN_STATUS_STOPPED)


def mark_task_stopped(task_id: str) -> int:
    if not task_id:
        return 0
    return _im.exec_any("message_user_stop_by_task", (task_id, task_id))


def get_messages(conversation_id: str, limit: int = 50, before_id: int = 0) -> list[dict]:
    if before_id > 0:
        rows = _im.read_all_any("messages_page_before", (conversation_id, before_id, limit))
    else:
        rows = _im.read_all_any("messages_page", (conversation_id, limit))
    rows = list(rows or [])
    rows.reverse()
    return [_row_to_msg(r) for r in rows]


def soft_delete_conversation(conv_id: str, deleted_by: int | str) -> bool:
    return _im.exec_any("conversation_soft_delete", (str(deleted_by), conv_id)) > 0


def has_deleted_task_conversation(user_id: int, repo_key: str = "", issue_number=0) -> bool:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key) if repo_key else ""
    if not rk:
        return False
    return _im.read_one_any(
        "conversation_deleted_by_repo_issue",
        (user_id, rk, native_issue_number(issue_number or 0))) is not None



_SANDBOX_ENGINE_NAME_RE = None


def _known_runtime_row_name(name: str) -> bool:
    n = (name or "").strip().lower()
    if not n:
        return False
    if ":" not in n:
        return _engines.is_known_engine_name(n)
    global _SANDBOX_ENGINE_NAME_RE
    if _SANDBOX_ENGINE_NAME_RE is None:
        import re as _re
        _SANDBOX_ENGINE_NAME_RE = _re.compile(
            r"^[a-z][a-z0-9-]{0,31}:[a-z0-9-]{1,48}:[a-z0-9-]{1,48}"
            r":(?:[0-9]{1,10}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$")
    if not _SANDBOX_ENGINE_NAME_RE.match(n):
        return False
    return _engines.is_known_engine_name(n.split(":")[0])


def _chat_config_candidate_rows(user_id: int):
    seen, out = set(), []
    for rows in (
        _chat_config_query_rows("chat_config_row_canonical", "chat_config_row_canonical_legacy",
                                (f"sess-cfg-{user_id}", user_id)),
        _chat_config_query_rows("chat_config_rows_by_user", "chat_config_rows_by_user_legacy",
                                (user_id,)),
    ):
        for r in rows:
            if r[0] not in seen:
                seen.add(r[0])
                out.append((r[0], tuple(r[1:])))
    return out


def _chat_config_query_rows(uid_name: str, legacy_name: str, params: tuple) -> list:
    try:
        return [tuple(r) for r in _im.read_all_any(uid_name, params)]
    except Exception:
        return [tuple(r) + ("",) for r in _im.read_all_any(legacy_name, params)]


_DANGLING_WARN_SEEN: dict = {}
_DANGLING_WARN_LIMIT = 256
_DANGLING_WARN_LOCK = threading.Lock()


def _mark_dangling_warned(key) -> bool:
    with _DANGLING_WARN_LOCK:
        if key in _DANGLING_WARN_SEEN:
            return False
        if len(_DANGLING_WARN_SEEN) >= _DANGLING_WARN_LIMIT:
            _DANGLING_WARN_SEEN.pop(next(iter(_DANGLING_WARN_SEEN)))
        _DANGLING_WARN_SEEN[key] = 1
        return True


def _chat_config_backfill_runtime_id(row_id: str, runtime_id: int,
                                     expected_runtime_id: int = 0) -> None:
    try:
        _im.exec_any("chat_config_runtime_id_backfill",
                     (int(runtime_id), row_id, int(expected_runtime_id or 0)))
    except Exception as e:
        log.warning(f"get_chat_config: backfill runtime_id failed (row={row_id}): {e}")


def _chat_config_row_engine(runtime_id: int, engine_uid: str = "", c=None, row_id: str = "") -> tuple:
    reason_unbound = "unbound"
    reason_missing = "engine_missing"
    _uid_dangling = False
    if engine_uid:
        urow = None
        _uid_query_ok = True
        try:
            urow = _im.read_one_any("agent_runtime_row_by_uid", (engine_uid,))
        except Exception as e:
            _uid_query_ok = False
            log.debug(f"get_chat_config: engine_uid track unavailable ({e})")
        if urow and urow[1]:
            if _known_runtime_row_name(urow[1]):
                _uid_rid = int(urow[0] or 0)
                if row_id and _uid_rid and _uid_rid != int(runtime_id or 0):
                    _chat_config_backfill_runtime_id(row_id, _uid_rid, runtime_id)
                return urow[1], True, "", _uid_rid
            log.warning(f"get_chat_config: engine_uid={engine_uid} 指向未知引擎 '{urow[1]}'，回退 runtime_id={runtime_id}")
        elif _uid_query_ok:
            _uid_dangling = True
            _msg = (f"get_chat_config: engine_uid={engine_uid} 失效（引擎行已删除），"
                    f"回退 runtime_id={runtime_id}")
            if _mark_dangling_warned(f"uid:{engine_uid}"):
                log.warning(_msg)
            else:
                log.debug(_msg)
    if not runtime_id:
        return "", (not _uid_dangling), (reason_missing if _uid_dangling else reason_unbound), 0
    brow = _im.read_one_any("agent_runtime_name_by_id", (runtime_id,))
    if not brow or not brow[0]:
        if _mark_dangling_warned(int(runtime_id)):
            log.warning(f"get_chat_config: runtime_id={runtime_id} 不存在（引擎行已删除），按未配置处理")
        else:
            log.debug(f"get_chat_config: runtime_id={runtime_id} 不存在（引擎行已删除），按未配置处理")
        return "", False, reason_missing, 0
    if not _known_runtime_row_name(brow[0]):
        log.warning(f"get_chat_config: runtime_id={runtime_id} 指向未知引擎 '{brow[0]}'，按未配置处理")
        return "", False, reason_missing, 0
    return brow[0], True, "", int(runtime_id)


def _pick_chat_config_row(user_id: int) -> tuple:
    cands = _chat_config_candidate_rows(user_id)
    if not cands:
        return None, None, "", ""
    first_reason = ""
    for _idx, (rid, cand) in enumerate(cands):
        name, usable, reason, resolved_rid = _chat_config_row_engine(
            cand[0], cand[3] if len(cand) > 3 else "", row_id=rid)
        if usable:
            if resolved_rid and int(cand[0] or 0) != int(resolved_rid):
                cand = (int(resolved_rid),) + cand[1:]
            return rid, cand, name, reason
        if _idx == 0:
            first_reason = reason
    rid, cand = cands[0]
    return rid, (0,) + cand[1:], "", (first_reason or "engine_missing")


def _read_chat_config_plugins(row_id) -> list:
    if not row_id:
        return []
    try:
        row = _im.read_one_any("chat_config_plugins_by_row", (row_id,))
        return _parse_plugins(row[0]) if row else []
    except Exception:
        return []


def get_chat_config(user_id: int) -> dict:
    picked_id, row, backend_name, reason = _pick_chat_config_row(user_id)
    if row is None:
        cfg = _chat_config_with_local_backend("", 0, "", 0, "", user_id=user_id)
        if cfg.get("runtime_id"):
            try:
                _write_chat_config_row(user_id, runtime_id=cfg["runtime_id"])
            except Exception as e:
                log.warning(f"get_chat_config materialize default failed: {e}")
        cfg["bound"] = bool(cfg.get("runtime_id"))
        cfg["reason"] = "" if cfg["bound"] else "unbound"
        cfg["plugins"] = []
        return cfg
    if picked_id != f"sess-cfg-{user_id}" and backend_name:
        log.info(f"get_chat_config: user_id={user_id} 命中历史遗留配置行 '{picked_id}'"
                 f"（写路径行为 'sess-cfg-{user_id}'），建议迁移合并")
    cfg = _chat_config_with_local_backend(backend_name, row[0] or 0, row[1] or "", row[2] or 0,
                                          "", engine_uid=(row[3] or "") if len(row) > 3 else "",
                                          user_id=user_id)
    cfg["plugins"] = _read_chat_config_plugins(picked_id)
    if reason in ("engine_missing", "unbound"):
        cfg["bound"] = False
        cfg["reason"] = reason
    else:
        cfg["bound"] = bool(cfg.get("runtime_id"))
        cfg["reason"] = "" if cfg["bound"] else "unbound"
    return cfg


def _chat_config_with_local_backend(backend, runtime_id, skill, skill_id,
                                    updated_at, engine_uid: str = "", user_id: int = 0) -> dict:
    if not backend and not runtime_id:
        try:
            _rid = _engines.resolve_local_engine(user_id, agent_type="chat") or 0
            if _rid:
                backend = _engines.engine_name(_rid) or ""
                runtime_id = _rid
        except Exception:
            pass
    return {"backend": backend, "runtime_id": runtime_id, "skill": skill, "skill_id": skill_id,
            "engine_uid": engine_uid, "updated_at": updated_at}


def _resolve_chat_runtime_id(backend: str) -> int:
    if not backend:
        return 0
    _rid = _engines.resolve_instance_id(backend, scope="user")
    if _rid is not None and _engines.scope_of_runtime(_rid) == "user" \
            and _engines.engine_allows_role(_rid, "chat"):
        return _rid
    if "-" not in backend:
        if _engines.get_execution_mode() != _engines.EXEC_MODE_REMOTE:
            _local = _engines.get_local_direct_runtime_id(backend)
            if _local and _engines.engine_allows_role(_local, "chat"):
                return _local
    _by_name = _engines.get_runtime_id_by_name(backend) or 0
    if _by_name and _engines.engine_allows_role(_by_name, "chat"):
        return _by_name
    _default = _engines.ensure_default_backend(backend) or 0
    if _default and _engines.engine_allows_role(_default, "chat"):
        return _default
    if _by_name or _default:
        log.warning(f"_resolve_chat_runtime_id: backend '{backend}' resolved to engine(s) without "
                    f"chat capability (by_name={_by_name}, default={_default}), "
                    f"chat fallback rejected (Issue #3396)")
    return 0


def _chat_config_engine_uid_rt(runtime_id: int) -> str:
    if not runtime_id:
        return ""
    try:
        row = _im.read_one_any("agent_runtime_engine_uid_by_id", (int(runtime_id),))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _write_chat_config_row(user_id: int, runtime_id: int = 0, skill: str = "", skill_id: int = 0,
                           plugins=None):
    _im.upsert_chat_config_row(user_id, runtime_id=runtime_id, skill=skill, skill_id=skill_id,
                               engine_uid=_chat_config_engine_uid_rt(runtime_id), plugins=plugins)


def set_chat_config(user_id: int, **kwargs):
    allowed = {"backend", "runtime_id", "skill", "skill_id", "plugins"}
    data = get_chat_config(user_id)
    for k, v in kwargs.items():
        if k in allowed and v is not None:
            data[k] = v
    explicit_rid = kwargs.get("runtime_id")
    if explicit_rid:
        try:
            runtime_id = int(explicit_rid)
        except (TypeError, ValueError):
            runtime_id = 0
    else:
        runtime_id = _resolve_chat_runtime_id(data.get("backend") or "")
    if data.get("skill") and not data.get("skill_id"):
        data["skill_id"] = _tokens.resolve_skill_id(data["skill"], user_id=user_id,
                                                    allow_user=True)
    _write_chat_config_row(user_id, runtime_id=runtime_id, skill=data["skill"],
                           skill_id=data.get("skill_id", 0), plugins=data.get("plugins") or [])
