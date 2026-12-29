from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from typing import Awaitable, Callable, Optional

from src.domains.mgmt import public as _mgmt_public


def _im_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())

_DB_ERRORS: tuple = (sqlite3.Error,)
try:
    from pymysql import err as _pymysql_err
    _DB_ERRORS = _DB_ERRORS + (_pymysql_err.MySQLError,)
except Exception:
    pass

_MYSQL_BACKEND_CACHE: Optional[bool] = None


def _safe_app_ref(app_id: str, channel_type: str = "") -> str:
    value = str(app_id or "")
    kind = str(channel_type or "").strip().lower()
    if kind == "slack" or value.startswith(("xoxb-", "xapp-")):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"slack:{digest}"
    if kind == "telegram" or _looks_like_telegram_token(value):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"telegram:{digest}"
    return value[:12]


def _looks_like_telegram_token(value: str) -> bool:
    head, sep, tail = str(value or "").partition(":")
    return bool(sep and head.isdigit() and len(tail) >= 10)

from src.domains.runtime.im.channel.capability import Capability
from src.domains.runtime.im.channel.card import self_check_card_capabilities
from src.domains.runtime.im.channel.channel import ChannelConfig
from src.domains.runtime.im.channel.message import InboundMessage
from src.domains.runtime.im.channel.registry import ChannelRegistry, default_registry
from src.domains.runtime.im.channel.types import ChatType, MsgType, Scope, Type

from src.domains.runtime.im.engine.dedup import InboundDedup, SqliteDedupStore
from src.domains.runtime.im.engine.egress import EGRESS_ENV, HandlerEgress, egress_mode, legacy_send_card_reply
from src.domains.runtime.im.engine.metrics import CountingSender, EngineMetrics
from src.domains.runtime.im.engine.router import Identity, Installation, Router
from src.domains.runtime.im.engine.session import SessionBinding
from src.domains.runtime.im.engine.replier import (
    Replier, binding_guide_steps, binding_guide_text, bind_failure_text,
    channel_label as _channel_label,
)
from src.domains.runtime.im.engine.supervisor import Supervisor

log = logging.getLogger(__name__)

ENGINE_ENV = "GRAPE_IM_ENGINE"
MODE_FILE_ENV = "GRAPE_IM_ENGINE_MODE_FILE"
EGRESS_MODE_FILE_ENV = "GRAPE_IM_EGRESS_MODE_FILE"
MODE_WATCH_INTERVAL = 5.0

def _repo_root(start: str) -> str:
    cur = os.path.dirname(os.path.abspath(start))
    while cur and cur != "/":
        if os.path.isdir(os.path.join(cur, "scripts", "migrations")):
            return cur
        cur = os.path.dirname(cur)
    return os.path.dirname(os.path.abspath(start))


_MIGRATION_PATH = os.path.join(
    _repo_root(__file__), "scripts", "migrations", "001_channel_tables.py",
)

_MIGRATION_004_PATH = os.path.join(
    _repo_root(__file__), "scripts", "migrations", "004_notify_outbox.py",
)

_MIGRATION_005_PATH = os.path.join(
    _repo_root(__file__), "scripts", "migrations", "005_outbox_purge_index.py",
)

_MIGRATION_014_PATH = os.path.join(
    _repo_root(__file__), "scripts", "migrations", "014_channel_health_owner_last_ok.py",
)

_CURRENT_ENGINE: "Optional[object]" = None


def set_current_engine(engine) -> None:
    global _CURRENT_ENGINE
    _CURRENT_ENGINE = engine


def get_current_engine():
    return _CURRENT_ENGINE


def kick_engine_scan() -> bool:
    kick = getattr(get_current_engine(), "kick_scan", None)
    if kick is None:
        return False
    try:
        return bool(kick())
    except Exception as e:
        log.warning("im engine kick_scan failed: %s", e)
        return False


_APP_SEEN_TABLE = (
    "CREATE TABLE IF NOT EXISTS bot_seen_messages ("
    " app_id TEXT, message_id TEXT, seen_at REAL, UNIQUE (app_id, message_id))"
)



def _mode_file_path() -> str:
    path = os.environ.get(MODE_FILE_ENV)
    if path:
        return path
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data", "im_engine_mode",
    )


def engine_mode() -> str:
    try:
        with open(_mode_file_path(), encoding="utf-8") as f:
            value = f.read().strip().lower()
        if value in ("on", "off"):
            return value
    except Exception:
        pass
    env = os.environ.get(ENGINE_ENV, "on").strip().lower()
    return "on" if env in ("on", "1", "true", "yes") else "off"





def _load_migration_module():
    from src.kernel.migration_loader import load_migration_module
    return load_migration_module("001_channel_tables")


def _load_migration_script(path: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(module_name, module)
    spec.loader.exec_module(module)
    return module


def run_startup_migration(db_path: str) -> dict:
    migrations = _load_migration_module()
    conn = _connect(db_path)
    try:
        from src.kernel import table_ownership as _own_tbl
        if _own_tbl.should_skip("bot_seen_messages"):
            log.info("[DDL_SKIP] `bot_seen_messages`: owner=runtime，非本域进程跳过")
        else:
            conn.execute(_APP_SEEN_TABLE)
        if not _own_tbl.should_skip("grape_t_channel_installation"):
            migrations.ensure_channel_tables(conn)
        if not _own_tbl.should_skip("grape_t_channel_health"):
            from src.domains.runtime.schema_ddl import _CHANNEL_HEALTH_DDL
            conn.execute(_CHANNEL_HEALTH_DDL)
        try:
            mig004 = _load_migration_script(_MIGRATION_004_PATH, "migrations_004")
            if mig004 is not None:
                mig004.ensure_notify_outbox_columns(conn)
        except Exception as e:
            log.warning("[startup-migration] 004 notify outbox columns failed: %s", e)
        try:
            mig005 = _load_migration_script(_MIGRATION_005_PATH, "migrations_005")
            if mig005 is not None:
                mig005.ensure_purge_index(conn)
        except Exception as e:
            log.warning("[startup-migration] 005 purge index failed: %s", e)
        mig_014 = {"added": [], "error": None}
        try:
            mig014 = _load_migration_script(_MIGRATION_014_PATH, "migrations_014")
            if mig014 is not None:
                added = mig014.ensure_owner_last_ok_columns(conn)
                mig_014["added"] = added
                if added:
                    log.info("[startup-migration] 014 channel health columns added: %s", added)
        except Exception as e:
            mig_014["error"] = str(e)
            log.warning("[startup-migration] 014 channel health columns failed: %s", e)
        conn.commit()
        return {"user": 0, "repo": 0, "installations": [],
                "backfill": "moved-to-002_drop_legacy_im",
                "migration_014": mig_014}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def default_db_path() -> str:
    env = os.environ.get("DEVOPS_DB_PATH")
    if env:
        return env
    from src.kernel import session_manager as _sm
    return _sm._db_path


_DB_OPEN_ERROR_LOGGED: set = set()


def _note_db_open_failure(db_path: str, exc: sqlite3.Error) -> None:
    key = os.path.abspath(db_path)
    if key not in _DB_OPEN_ERROR_LOGGED:
        _DB_OPEN_ERROR_LOGGED.add(key)
        log.error(
            "[db] cannot open sqlite db path=%s (DEVOPS_DB_PATH %s): %s "
            "— reported once per path, retries stay silent until recovered",
            db_path,
            "set" if os.environ.get("DEVOPS_DB_PATH") else "not set",
            exc,
        )
    exc._db_open_logged = True


def _connect(db_path: str):
    if _is_mysql_backend():
        return _SharedConn(_shared_db())
    try:
        from src.kernel.db_health import SelfHealingSQLiteDB

        def _new_conn():
            c = sqlite3.connect(db_path)
            c.execute("PRAGMA busy_timeout=5000")
            return c

        return SelfHealingSQLiteDB(_new_conn, db_path)
    except sqlite3.Error as e:
        _note_db_open_failure(db_path, e)
        raise


def _is_mysql_backend() -> bool:
    global _MYSQL_BACKEND_CACHE
    if _MYSQL_BACKEND_CACHE is None:
        try:
            from src.kernel.session_manager import _is_mysql_backend as _probe
            _MYSQL_BACKEND_CACHE = bool(_probe())
        except Exception:
            _MYSQL_BACKEND_CACHE = False
    return _MYSQL_BACKEND_CACHE


def _reset_backend_cache() -> None:
    global _MYSQL_BACKEND_CACHE
    _MYSQL_BACKEND_CACHE = None


def _shared_db():
    from src.kernel.session_manager import db
    return db


class _SharedConn:

    __slots__ = ("_db",)

    def __init__(self, db) -> None:
        self._db = db

    def execute(self, sql, params=None):
        return self._db.execute(sql, params)

    def executescript(self, sql):
        return self._db.executescript(sql)

    def cursor(self):
        return self._db.cursor()

    def commit(self):
        return self._db.commit()

    def rollback(self):
        return self._db.rollback()

    def close(self) -> None:
        return None


def ensure_channel_schema(conn) -> None:
    from src.kernel import table_ownership as _own
    if _own.should_skip("grape_t_channel_installation"):
        return
    _load_migration_module().ensure_channel_tables(conn)


def ensure_notify_outbox_schema(conn) -> list:
    mig004 = _load_migration_script(_MIGRATION_004_PATH, "migrations_004")
    added = mig004.ensure_notify_outbox_columns(conn) if mig004 is not None else []
    try:
        mig005 = _load_migration_script(_MIGRATION_005_PATH, "migrations_005")
        if mig005 is not None:
            mig005.ensure_purge_index(conn)
    except Exception as e:
        log.warning("[startup-migration] 005 purge index failed: %s", e)
    return added



def _legacy_installation_key(scope: str, owner_user_id: str, repo_key: str) -> str:
    return repo_key if scope == "repo" else str(owner_user_id)


_feishu_api_cache: dict = {}

_pending_api_closes: list = []

_api_close_tasks: set = set()


async def _close_api_quietly(api, app_id: str = "") -> None:
    close = getattr(api, "close", None)
    if close is None:
        return
    try:
        result = close()
        if hasattr(result, "__await__"):
            await result
    except Exception as e:
        log.warning("[im-engine] im api close failed app=%s: %r", app_id, e)


def _schedule_api_close(api, app_id: str = "") -> None:
    if api is None or getattr(api, "close", None) is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _pending_api_closes.append((api, app_id))
        return
    task = loop.create_task(_close_api_quietly(api, app_id))
    _api_close_tasks.add(task)
    task.add_done_callback(_api_close_tasks.discard)


async def _drain_pending_api_closes() -> None:
    pending = list(_pending_api_closes)
    _pending_api_closes.clear()
    for api, app_id in pending:
        await _close_api_quietly(api, app_id)


def feishu_api(app_id: str = ""):
    api = _feishu_api_cache.get(app_id)
    if api is None:
        from src.domains.runtime.im.feishu_async import FeishuAsync
        api = FeishuAsync()
        _feishu_api_cache[app_id] = api
    return api


def get_active_installation(scope: str = "user", *, owner_user_id: str = "", repo_key: str = "",
                            channel_type: str = "", app_id: str = "") -> Optional[dict]:
    scope = scope or "user"
    key = _legacy_installation_key(scope, owner_user_id, repo_key)
    try:
        row = _mgmt_public.installation_active_row_any(scope, key, channel_type)
        if not row:
            return None
        try:
            cfg = json.loads(row[5] or "{}")
        except Exception:
            cfg = {}
        return {"installation_id": row[0], "channel_type": row[1], "scope": row[2],
                "owner_user_id": row[3], "repo_key": row[4], "config": cfg}
    except Exception as e:
        log.warning("get_active_installation failed (scope=%s, via mgmt any-primitive): %s", scope, e)
        return None


def _installation_cross_write(key_base: str, payload: dict, apply_fn,
                              *, action: str = "installation_write") -> bool:
    try:
        from src.kernel.domain_read import mgmt_lib as _mgmt_lib_xw
        from src.kernel import cross_write as _xw
    except ImportError as _e:
        log.warning("installation cross-write kernel import unavailable, direct any-primitive: %s", _e)
        apply_fn()
        return True
    _lib = _mgmt_lib_xw(foreign_only=True)
    if _lib is not None:
        def _apply_via_lib() -> None:
            apply_fn()

        _res = _xw.submit(
            "mgmt", action,
            _xw.unique_key(key_base), payload, _apply_via_lib)
        if _res.get("status") == "failed":
            log.warning("installation cross-write queued for retry: %s", _res.get("error"))
            return False
        return True
    apply_fn()
    return True


def sync_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                      app_id: str = "", app_secret: str = "",
                      channel_type: str = "feishu",
                      extra_config: Optional[dict] = None) -> bool:
    if not app_id:
        return False
    scope = scope or "user"
    key = _legacy_installation_key(scope, owner_user_id, repo_key)
    try:
        _cfg_raw = _mgmt_public.installation_config_by_app_any(app_id, scope, key)
        existing = {}
        if _cfg_raw:
            try:
                existing = json.loads(_cfg_raw) or {}
            except Exception:
                existing = {}
        secret = app_secret or str(existing.get("app_secret", ""))
        if not secret:
            return False
        installation_config: dict = dict(existing) if isinstance(existing, dict) else {}
        installation_config["app_id"] = app_id
        installation_config["app_secret"] = secret
        for cfg_key, value in (extra_config or {}).items():
            if value:
                installation_config[cfg_key] = value

        def _apply_sync() -> None:
            _mgmt_public.installation_upsert_any(
                channel_type, scope, str(owner_user_id or ""), repo_key or "",
                installation_config, app_id)
            _mgmt_public.installation_activate_any(app_id, scope, key)

        import hashlib as _hl
        _app_fp = _hl.sha256(str(app_id).encode("utf-8")).hexdigest()[:12]
        _SENSITIVE_CFG_KEYS = ("app_id", "app_secret", "bot_token", "app_token")
        _payload_cfg = {k: v for k, v in installation_config.items()
                        if k not in _SENSITIVE_CFG_KEYS}
        _wrote = _installation_cross_write(
            f"installation-sync:{channel_type}:{scope}:{_app_fp}",
            {"scope": scope, "app_fp": _app_fp, "channel_type": channel_type,
             "owner_user_id": owner_user_id, "repo_key": repo_key,
             "key": key, "config": _payload_cfg},
            _apply_sync, action="installation_write")
        if not _wrote:
            log.warning("installation sync via cross-write FAILED (queued for drain): "
                        "scope=%s app=%s", scope, _safe_app_ref(app_id, channel_type))
            return False
        kick_engine_scan()
        return True
    except Exception as e:
        log.warning("grape_t_channel_installation sync failed (scope=%s app=%s): %s",
                    scope, _safe_app_ref(app_id, channel_type), e)
        return False


def revoke_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                        app_id: str = "", channel_type: str = "feishu") -> bool:
    if not app_id:
        return False
    scope = scope or "user"
    key = _legacy_installation_key(scope, owner_user_id, repo_key)
    try:
        _revoked_rows = [0]

        def _apply_revoke() -> None:
            _revoked_rows[0] = _mgmt_public.installation_revoke_any(
                channel_type, scope, app_id, key)

        import hashlib as _hl_r
        _app_fp_r = _hl_r.sha256(str(app_id).encode("utf-8")).hexdigest()[:12]
        _wrote_r = _installation_cross_write(
            f"installation-revoke:{channel_type}:{scope}:{_app_fp_r}",
            {"scope": scope, "app_fp": _app_fp_r, "channel_type": channel_type,
             "key": key},
            _apply_revoke, action="installation_revoke")
        if not _wrote_r:
            log.warning("installation revoke via cross-write FAILED (queued for drain): "
                        "scope=%s app=%s", scope, _safe_app_ref(app_id, channel_type))
            return False
        if _revoked_rows[0] > 0:
            kick_engine_scan()
        return _revoked_rows[0] > 0
    except Exception as e:
        log.warning("grape_t_channel_installation revoke failed (scope=%s app=%s): %s",
                    scope, _safe_app_ref(app_id, channel_type), e)
        return False


def supersede_prior_wechat_installs(owner_user_id: str, keep_app_id: str,
                                    ilink_user_id: str = "") -> int:
    owner = str(owner_user_id or "")
    keep_app = str(keep_app_id or "")
    if not owner or not keep_app:
        return 0
    try:
        keep_id = _mgmt_public.installation_id_by_user_app_any(keep_app, owner)
        if not keep_id:
            return 0
        rows = _mgmt_public.installation_user_active_rows_any(owner)
    except _DB_ERRORS as e:
        log.warning("im supersede: list installations failed owner=%s: %r", owner, e)
        return 0
    retired = 0
    for rid, ctype, cfg_raw in rows:
        try:
            rid = str(rid)
            if str(ctype or "").lower() != "wechat" or rid == str(keep_id):
                continue
            if isinstance(cfg_raw, str):
                cfg = json.loads(cfg_raw or "{}")
            else:
                cfg = dict(cfg_raw or {})
        except Exception as _e:
            log.warning("im supersede: skip unparsable config rid=%s: %r", rid, _e)
            continue
        app = str(cfg.get("app_id") or "")
        if app == keep_app:
            continue
        same_account = bool(ilink_user_id) and str(cfg.get("ilink_user_id") or "") == str(ilink_user_id)
        placeholder = (not cfg.get("baseurl")) and str(cfg.get("bot_token") or "") == app
        if not (same_account or placeholder):
            continue
        try:
            for pid, stable, uid in _mgmt_public.sender_identities_by_installation(rid):
                if uid:
                    _mgmt_public.sender_identity_bind(
                        str(keep_id), str(pid), str(stable or ""), str(uid))
        except _DB_ERRORS as e:
            log.warning("im supersede: migrate identity failed inst=%s: %r", rid, e)
        try:
            _mgmt_public.installation_set_status_any("revoked", rid)
            retired += 1
        except _DB_ERRORS as e:
            log.warning("im supersede: revoke failed inst=%s: %r", rid, e)
    if retired:
        log.info("im supersede: wechat owner=%s keep=%s retired=%d",
                 owner, _safe_app_ref(keep_app, "wechat"), retired)
    return retired



class SqliteBindingStore:

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    def get(self, installation_id: str, key: str) -> Optional[SessionBinding]:
        try:
            row = _mgmt_public.chat_binding_get(installation_id, key)
        except _DB_ERRORS:
            return None
        if not row:
            return None
        return SessionBinding(
            installation_id=row[0],
            binding_key=row[1],
            chat_type=row[2] or "p2p",
            scope=Scope(row[3] or "user"),
            repo_key=row[4] or "",
            agent_type=row[5] or "chat",
            runtime_session_id=row[6] or "",
            config=json.loads(row[7] or "{}"),
        )

    def upsert(self, binding: SessionBinding, channel_type: str = "feishu") -> SessionBinding:
        scope_value = binding.scope.value if hasattr(binding.scope, "value") else str(binding.scope)
        _mgmt_public.chat_binding_upsert(
            binding.installation_id, binding.binding_key, str(uuid.uuid4()), channel_type,
            binding.chat_type, scope_value, binding.repo_key, binding.agent_type,
            binding.runtime_session_id, json.dumps(binding.config, ensure_ascii=False),
            _im_now())
        return binding


class _TypedBindingStore:

    def __init__(self, inner, channel_type: str) -> None:
        self._inner = inner
        self._type = channel_type

    def get(self, installation_id: str, key: str) -> Optional[SessionBinding]:
        return self._inner.get(installation_id, key)

    def upsert(self, binding: SessionBinding) -> SessionBinding:
        return self._inner.upsert(binding, channel_type=self._type)


def _append_message_sync(db_path: str, installation_id: str, msg: InboundMessage) -> bool:
    mid = msg.message_id or msg.event_id
    try:
        _mgmt_public.inbound_message_save_and_mark(
            installation_id, mid, msg.source.chat_id, msg.source.sender_id, msg.text or "")
        return True
    except _DB_ERRORS as e:
        log.warning("[im-engine] append_message failed inst=%s mid=%s: %s",
                    installation_id, mid, e)
        return False



def _lookup_user_sync(db_path: str, installation_id: str, open_id: str,
                      channel_type: str = "feishu") -> str:
    if not open_id:
        return ""
    try:
        _uid = _mgmt_public.sender_identity_user(installation_id, open_id)
        if _uid:
            return _uid
    except _DB_ERRORS:
        pass
    try:
        _uid = _mgmt_public.mapped_user_by_channel(open_id, channel_type)
        if _uid:
            return _uid
    except _DB_ERRORS:
        pass
    return ""


_BIND_WORDS = ("/绑定", "/bind me", "/bindme", "绑定我", "绑定账号")

_HELP_WORDS = ("/help", "/帮助", "/?", "help", "帮助")

def _unbound_help_text(channel_type: str = "feishu") -> str:
    label = _channel_label(channel_type)
    lines = [
        "❓ 帮助",
        f"你的{label}账号还没绑定 grape 账号，所以现在只认绑定指令。",
        *(f"· {step}" for step in binding_guide_steps(channel_type, group=True)),
        "· 绑定之后回复 /help 可以看全部命令",
    ]
    return "\n".join(lines) + "\n"


_BIND_CONFIRM_WORDS = ("/确认绑定", "确认绑定", "/confirm bind")
_BIND_CANCEL_WORDS = ("/取消绑定", "取消绑定", "/cancel bind")
_WHOAMI_WORDS = ("/我是谁", "我是谁", "/whoami")

_GROUP_HINT = "群里也可以直接点按钮；如果你想用打字的方式，请先 @我 再发命令。"


def _identity_card(title: str, body: str,
                   buttons: "list[tuple[str, str, str]]") -> dict:
    actions = []
    for label, cmd, style in buttons:
        btn: dict = {"tag": "button", "text": {"tag": "plain_text", "content": label},
                     "value": {"cmd": cmd}}
        if style:
            btn["type"] = style
        actions.append(btn)
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue",
                   "title": {"tag": "plain_text", "content": title}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {"tag": "action", "actions": actions},
        ],
    }


def _binding_guide_card(body: str) -> dict:
    return _identity_card("需要先绑定你的账号", body, [
        ("✅ 绑定我", "/绑定", "primary"),
        ("👤 我是谁", "/我是谁", ""),
        ("❓ 帮助", "/help", ""),
    ])


def _classify_bind_failure(inst_view: Installation, msg: InboundMessage) -> str:
    if inst_view.scope != "user":
        return "scope"
    if not str(inst_view.owner_user_id or ""):
        return "no_owner"
    if not str(msg.source.sender_id or ""):
        return "no_platform_user"
    return "db_error"


def _bind_confirm_card(label: str, group: bool = False, channel_type: str = "feishu") -> dict:
    body = (f"将把你的{_channel_label(channel_type)}身份绑定为 grape 用户 **{label}**。\n"
            "个人机器人没有单独的账号体系，绑定后你的操作都记在这个 grape 账号下。")
    if group:
        body += "\n" + _GROUP_HINT
    return _identity_card("确认绑定这个账号？", body, [
        ("✅ 确认绑定", "/确认绑定", "primary"),
        ("❌ 取消", "/取消绑定", ""),
    ])


def _account_label_sync(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    name = ""
    try:
        row = _mgmt_public.get_grape_account_by_id(uid)
        if isinstance(row, dict):
            name = str(row.get("nickname") or row.get("username") or "")
    except Exception:
        name = ""
    return f"{name}（ID {uid}）" if name else f"ID {uid}"


def _bind_identity_sync(db_path: str, installation_id: str, scope: str,
                        owner_user_id: str, platform_user_id: str,
                        stable_id: str = "") -> str:
    if scope != "user" or not str(owner_user_id) or not platform_user_id:
        return ""
    try:
        _mgmt_public.sender_identity_bind(
            installation_id, platform_user_id, stable_id, str(owner_user_id))
        return str(owner_user_id)
    except _DB_ERRORS as e:
        log.warning("im engine bind identity failed: %r", e)
        return ""


def _update_installation_config_sync(db_path: str, app_id: str,
                                       mutate: Callable[[dict], None]) -> bool:
    try:
        rows = _mgmt_public.installation_active_configs_any()
    except _DB_ERRORS:
        return False
    for row in rows:
        try:
            config = json.loads(row[1] or "{}")
        except Exception:
            config = {}
        if str(config.get("app_id", "")) != app_id:
            continue
        mutate(config)
        try:
            _mgmt_public.installation_set_config_any(
                json.dumps(config, ensure_ascii=False), row[0])
        except _DB_ERRORS:
            return False
        return True
    return False


def _telegram_offset_loader(db_path: str, app_id: str) -> Callable[[], int]:
    def load() -> int:
        inst = _lookup_installation_by_app_sync(db_path, app_id)
        config = (inst or {}).get("config") or {}
        try:
            return int(config.get("telegram_offset", 0) or 0)
        except Exception:
            return 0
    return load


def _telegram_offset_persist(db_path: str, app_id: str) -> Callable[[int], None]:
    def persist(value: int) -> None:
        def mutate(config: dict) -> None:
            config["telegram_offset"] = int(value)
        _update_installation_config_sync(db_path, app_id, mutate)
    return persist


def _wechat_cursor_loader(db_path: str, app_id: str) -> Callable[[], str]:
    def load() -> str:
        inst = _lookup_installation_by_app_sync(db_path, app_id)
        config = (inst or {}).get("config") or {}
        return str(config.get("cursor", "") or "")
    return load


def _wechat_cursor_persist(db_path: str, app_id: str) -> Callable[[str], None]:
    def persist(value: str) -> None:
        def mutate(config: dict) -> None:
            config["cursor"] = str(value or "")
        _update_installation_config_sync(db_path, app_id, mutate)
    return persist


def _lookup_installation_by_app_sync(db_path: str, app_id: str) -> Optional[dict]:
    try:
        rows = _mgmt_public.installation_active_installs_any()
    except _DB_ERRORS:
        return None
    for row in rows:
        try:
            config = json.loads(row[4] or "{}")
        except Exception:
            config = {}
        if str(config.get("app_id", "")) == app_id:
            return {
                "installation_id": row[0], "scope": row[1], "owner_user_id": row[2],
                "repo_key": row[3], "config": config, "status": row[5],
            }
    return None



def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        return

    def _log(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.warning("im engine outbound task failed: %r", exc)

    task.add_done_callback(_log)


def _raw_card_context(msg: InboundMessage) -> tuple:
    reply_id = msg.reply_to.message_id if msg.reply_to else ""
    raw = msg.raw if isinstance(msg.raw, dict) else {}
    ev = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    ctx_ = ev.get("context") if isinstance(ev.get("context"), dict) else {}
    if not reply_id:
        reply_id = str(ctx_.get("open_message_id") or "")
    value = None
    if isinstance(ev.get("action"), dict):
        v = ev["action"].get("value")
        value = v if isinstance(v, dict) else None
    if value is None and isinstance(raw.get("action_value"), dict):
        value = raw["action_value"]
    token = str(ev.get("token") or raw.get("token") or "")
    return reply_id, value, token[:200]


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _reply_msg_id(msg: InboundMessage) -> str:
    return _raw_card_context(msg)[0] or msg.message_id


def _msg_id_validator_for(channel_type: str):
    if str(channel_type).lower() in ("dingtalk", "wecom", "slack", "wechat"):
        from src.domains.runtime.im.engine.egress import _always_valid
        return _always_valid
    from src.domains.runtime.im.engine.egress import _is_feishu_id_valid
    return _is_feishu_id_valid


def dingtalk_card_mode(raw: dict) -> tuple[str, str]:
    raw = raw if isinstance(raw, dict) else {}
    cards = raw.get("dingtalk_cards")
    tpl = str((cards or {}).get("card") or "") if isinstance(cards, dict) else ""
    if not tpl:
        return "action_card", ""
    try:
        from src.domains.runtime.im.adapters.dingtalk.cards import card_mode_enabled
        switched_on = card_mode_enabled()
    except Exception:
        switched_on = False
    if not (raw.get("cards_enabled") and switched_on):
        return "action_card", tpl
    return "interactive", tpl


def _card_renderer_for(channel_type: str):
    from src.domains.runtime.im.channel.card import BUILTIN_CARD_RENDERERS
    if str(channel_type).lower() in BUILTIN_CARD_RENDERERS:
        if str(channel_type).lower() == "dingtalk":
            from src.domains.runtime.im.channel.renderers.dingtalk import DingtalkCardRenderer
            return DingtalkCardRenderer()
        if str(channel_type).lower() == "wecom":
            from src.domains.runtime.im.channel.renderers.wecom import WecomCardRenderer
            return WecomCardRenderer()
        if str(channel_type).lower() == "slack":
            from src.domains.runtime.im.channel.renderers.slack import SlackCardRenderer
            return SlackCardRenderer()
        if str(channel_type).lower() == "telegram":
            from src.domains.runtime.im.channel.renderers.telegram import TelegramCardRenderer
            return TelegramCardRenderer()
        if str(channel_type).lower() == "wechat":
            from src.domains.runtime.im.channel.renderers.wechat import WechatCardRenderer
            return WechatCardRenderer()
        from src.domains.runtime.im.channel.renderers.feishu import FeishuCardRenderer
        return FeishuCardRenderer()
    return None


def _inbound_to_parsed(msg: InboundMessage) -> dict:
    image_key = ""
    file_key = ""
    for ref in msg.media_refs or []:
        if ref.type == MsgType.IMAGE:
            image_key = ref.storage_key
        elif ref.type in (MsgType.FILE, MsgType.MEDIA):
            file_key = ref.storage_key
    _ctype = msg.source.channel_type
    parsed = {
        "type": "message",
        "chat_id": msg.source.chat_id,
        "channel_type": str(getattr(_ctype, "value", _ctype) or ""),
        "chat_type": msg.source.chat_type.value,
        "sender_open_id": msg.source.sender_id,
        "sender_id": msg.source.sender_id,
        "sender_union_id": msg.source.sender_stable_id,
        "message_id": msg.message_id,
        "msg_type": msg.type.value if isinstance(msg.type, MsgType) else "text",
        "text": msg.text,
        "image_key": image_key,
        "file_key": file_key,
        "command_text": msg.command_text,
        "reply_to_message_id": (msg.reply_to.message_id if msg.reply_to else ""),
    }
    raw = msg.raw if isinstance(msg.raw, dict) else {}
    ev = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    ev_ctx = ev.get("context") if isinstance(ev.get("context"), dict) else {}
    reply_id = (msg.reply_to.message_id if msg.reply_to else "") or str(ev_ctx.get("open_message_id") or "")
    if reply_id:
        parsed["_reply_id"] = reply_id
    card_value = (ev.get("action") or {}).get("value") if isinstance(ev.get("action"), dict) else None
    if not isinstance(card_value, dict):
        card_value = raw.get("action_value")
    if isinstance(card_value, dict) and card_value:
        parsed["_card_value"] = card_value
    token = str(ev.get("token") or raw.get("token") or "")
    if token:
        parsed["_action_token"] = token[:200]
    return parsed


def _channel_alert_sink(state: dict, reason: str) -> None:
    try:
        from src.domains.runtime.im.notify import notify_channel_unavailable
        notify_channel_unavailable(state, reason)
    except Exception as e:
        log.warning("[im-engine] channel alert notify failed: %s", e)


class ImEngine:

    def __init__(
        self,
        db_path: str,
        *,
        instance_id: str = "",
        registry: Optional[ChannelRegistry] = None,
        lease_store=None,
        api_factory: Optional[Callable] = None,
        ctx_factory: Optional[Callable] = None,
        process_chat: Optional[Callable] = None,
        process_vod: Optional[Callable] = None,
        process_command: Optional[Callable] = None,
        handle_selection: Optional[Callable] = None,
        get_pending_selection: Optional[Callable] = None,
        channel_builder: Optional[Callable] = None,
        scan_interval: float = 30.0,
    ) -> None:
        self.db_path = db_path
        if not instance_id:
            from src.domains.runtime.im.bot_lease import generate_instance_id
            self.instance_id = generate_instance_id()
        else:
            self.instance_id = instance_id
        self._registry = registry
        self._lease_store = lease_store
        self._api_factory = api_factory
        self._ctx_factory = ctx_factory
        self._process_chat = process_chat
        self._process_vod = process_vod
        self._process_command = process_command
        self._handle_selection = handle_selection
        self._get_pending_selection = get_pending_selection
        self._channel_builder = channel_builder
        self._scan_interval = scan_interval
        self.supervisor: Optional[Supervisor] = None
        self._running = False
        self._built_apps: dict[str, str] = {}
        self._ctx_cache: dict[str, tuple] = {}
        self._api_overrides: dict[str, object] = {}
        self._repliers: dict[str, tuple] = {}
        self._dedup = InboundDedup(SqliteDedupStore())
        self._bindings = SqliteBindingStore(db_path)
        self._metrics = EngineMetrics()
        self.migration_014_error: Optional[str] = None
        from src.domains.runtime.im.channel_health import ChannelHealthStore, ChannelHealthTracker
        self.health_tracker = ChannelHealthTracker(
            store=ChannelHealthStore(),
            metrics=self._metrics,
            instance_id=self.instance_id,
            installations_provider=self._channel_installations,
            alert_sink=_channel_alert_sink,
        )

    def _channel_installations(self) -> list:
        try:
            from src.domains.runtime.im.engine.installations import _list_installations_with_factory
            return _list_installations_with_factory(lambda: _connect(self.db_path))
        except Exception as e:
            log.warning("[im-engine] health installations snapshot failed: %s", e)
            return []


    async def start(self) -> None:
        if self._running:
            return
        stats = await asyncio.to_thread(run_startup_migration, self.db_path)
        mig_014 = stats.get("migration_014") or {}
        mig_014_error = mig_014.get("error")
        if mig_014_error:
            self.migration_014_error = str(mig_014_error)
            log.error("IM engine: migration 014 failed: %s", mig_014_error)
        else:
            self.migration_014_error = None
            log.info("IM engine: migration ok (user=%s repo=%s)",
                     stats.get("user", 0), stats.get("repo", 0))

        registry = self._registry or default_registry()
        lease = self._lease_store
        if lease is None:
            from src.domains.runtime.im.bot_lease import BotLeaseStore, generate_instance_id
            self.instance_id = self.instance_id or generate_instance_id()
            lease = BotLeaseStore(instance_id=self.instance_id)

        from src.domains.runtime.im.engine.installations import SqliteInstallationProvider
        provider = SqliteInstallationProvider(lambda: _connect(self.db_path))
        self.supervisor = Supervisor(
            registry=registry,
            instance_id=self.instance_id,
            lease_store=lease,
            installation_provider=provider,
            scan_interval=self._scan_interval,
            metrics=self._metrics,
        )
        registry.register(Type.FEISHU, self._feishu_factory)
        registry.register(Type.DINGTALK, self._dingtalk_factory)
        registry.register(Type.WECOM, self._wecom_factory)
        registry.register(Type.SLACK, self._slack_factory)
        registry.register(Type.TELEGRAM, self._telegram_factory)
        registry.register(Type.WECHAT, self._wechat_factory)
        try:
            from src.domains.runtime.im.adapters.dingtalk.outbound import DINGTALK_CAPABILITIES
            from src.domains.runtime.im.adapters.feishu.outbound import FEISHU_CAPABILITIES
            from src.domains.runtime.im.adapters.slack.outbound import SLACK_CAPABILITIES
            from src.domains.runtime.im.adapters.telegram.outbound import TELEGRAM_CAPABILITIES
            from src.domains.runtime.im.adapters.wechat.outbound import WECHAT_CAPABILITIES
            from src.domains.runtime.im.adapters.wecom.outbound import WECOM_CAPABILITIES
            problems = self_check_card_capabilities({
                "feishu": FEISHU_CAPABILITIES, "dingtalk": DINGTALK_CAPABILITIES,
                "wecom": WECOM_CAPABILITIES, "slack": SLACK_CAPABILITIES,
                "telegram": TELEGRAM_CAPABILITIES, "wechat": WECHAT_CAPABILITIES})
            for problem in problems:
                log.warning("[im-engine] card capability self-check: %s", problem)
        except Exception as e:
            log.warning("[im-engine] card capability self-check failed: %s", e)
        self._running = True
        await self.supervisor.start()
        log.info("IM engine: started (instance_id=%s)", self.instance_id)

    async def stop(self) -> None:
        self._running = False
        if self.supervisor:
            await self.supervisor.stop()
            self.supervisor = None
        self._built_apps.clear()
        await self._close_cached_apis()
        self._repliers.clear()
        close_dedup = getattr(self._dedup, "close", None)
        if callable(close_dedup):
            await asyncio.to_thread(close_dedup)
        if get_current_engine() is self:
            set_current_engine(None)
        log.info("IM engine: stopped")

    def kick_scan(self) -> bool:
        sup = self.supervisor
        kick = getattr(sup, "kick", None)
        if kick is None:
            return False
        try:
            return bool(kick())
        except Exception as e:
            log.warning("[im-engine] kick_scan failed: %s", e)
            return False

    def health(self) -> dict:
        sup = self.supervisor
        snap = self._metrics.snapshot()
        return {
            "engine": "on",
            "instance_id": self.instance_id,
            "running": self._running,
            "channels": len(sup._channels) if sup else 0,
            "egress_mode": egress_mode(),
            **snap,
        }


    def _ctx_for(self, inst: dict) -> tuple:
        app_id = str((inst.get("config") or {}).get("app_id", ""))
        cached = self._ctx_cache.get(app_id)
        if cached is not None:
            return cached
        if self._ctx_factory is not None:
            pair = (self._ctx_factory(inst), self._api_factory() if self._api_factory else None)
        else:
            from src.domains.runtime.im.feishu_async import BotContext, FeishuAsync
            scope = inst.get("scope", "user")
            bot_type = "vod_bot" if scope == "repo" else "chat_bot"
            ctx = BotContext(
                app_id=app_id,
                app_secret=str((inst.get("config") or {}).get("app_secret", "")),
                bot_type=bot_type,
            )
            api = (self._api_overrides.get(app_id)
                   or (FeishuAsync() if (self._api_factory is None) else self._api_factory()))
            pair = (ctx, api)
        self._ctx_cache[app_id] = pair
        return pair

    def _dispatch_agent(self, inst: dict, msg: InboundMessage) -> Awaitable:
        ctx, api = self._ctx_for(inst)
        parsed = _inbound_to_parsed(msg)
        handler_arg = self._handler_arg(inst, ctx, api, msg)
        if ctx.bot_type == "vod_bot":
            fn = self._process_vod or self._legacy_process_vod()
            return fn(ctx, handler_arg, parsed)
        fn = self._process_chat or self._legacy_process_chat()
        return fn(ctx, handler_arg, parsed)

    def _handler_arg(self, inst: dict, ctx, api, msg: InboundMessage | None = None):
        if egress_mode() != "replier":
            return api
        route = msg.source.chat_id if msg is not None else ""
        return self._egress_for(inst, ctx, api, route=route)

    def _egress_for(self, inst: dict, ctx, api, route: str = "") -> HandlerEgress:
        app_id = str((inst.get("config") or {}).get("app_id", ""))
        entry = self._repliers.get(app_id)
        replier = entry[0] if entry else None
        channel_type = entry[1] if entry else "feishu"
        return HandlerEgress(api, replier, metrics=self._metrics,
                             msg_id_validator=_msg_id_validator_for(channel_type),
                             default_route=route,
                             card_renderer=_card_renderer_for(channel_type))

    def _legacy_process_chat(self):
        from src.domains.runtime.im.handler_async import process_chat_async
        return process_chat_async

    def _legacy_process_vod(self):
        from src.domains.runtime.im.vod_handler_async import process_vod_async
        return process_vod_async

    def _legacy_process_command(self):
        from src.domains.runtime.im.handler_async import process_command_async
        return process_command_async

    def _legacy_handle_selection(self):
        from src.domains.runtime.im.handler_async import _handle_selection
        return _handle_selection

    def _legacy_get_pending_selection(self):
        from src.domains.runtime.im.handler_async import _get_pending_selection
        return _get_pending_selection


    async def _close_cached_apis(self) -> None:
        pairs = list(self._ctx_cache.values())
        self._ctx_cache.clear()
        for pair in pairs:
            if not (isinstance(pair, tuple) and len(pair) > 1):
                continue
            ctx, api = pair[0], pair[1]
            await _close_api_quietly(api, str(getattr(ctx, "app_id", "") or ""))
        for app_id, api in list(_feishu_api_cache.items()):
            _feishu_api_cache.pop(app_id, None)
            await _close_api_quietly(api, app_id)
        await _drain_pending_api_closes()

    def _drop_cached_ctx(self, app_id: str) -> None:
        pair = self._ctx_cache.pop(app_id, None)
        if pair is None:
            return
        api = pair[1] if isinstance(pair, tuple) and len(pair) > 1 else None
        _schedule_api_close(api, app_id)

    def _prune_built_apps(self) -> None:
        sup = self.supervisor
        if not self._built_apps:
            return
        live = set(sup._channels) if sup is not None else set()
        for app_id, inst_id in list(self._built_apps.items()):
            if inst_id not in live:
                del self._built_apps[app_id]
                self._drop_cached_ctx(app_id)

    def _feishu_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.feishu.outbound import FeishuSender

        def _build_channel(cfg_, sender):
            from src.domains.runtime.im.adapters.feishu.channel import FeishuChannel

            app_id = str((getattr(cfg_, "raw", {}) or {}).get("app_id", "") or "")

            def _chat_kind(chat_id: str):
                pair = self._ctx_cache.get(app_id)
                if not pair or len(pair) < 2 or pair[1] is None:
                    return False
                return pair[1].is_group_chat(pair[0], chat_id)

            return FeishuChannel(cfg_, sender, chat_kind_fetcher=_chat_kind)

        return self._channel_factory(cfg, "feishu", FeishuSender, _build_channel)

    def _seen_callbacks(self, app_id: str, channel_type: str):
        from src.domains.runtime.im import seen_store
        inst = _lookup_installation_by_app_sync(
            getattr(self, "db_path", ""), app_id)
        identity = str((inst or {}).get("installation_id") or app_id)

        def loader(*_args):
            return seen_store.load_seen_ids(identity, channel=channel_type)

        def persist(*args):
            mid = str(args[-1]) if args else ""
            if mid:
                seen_store.check_and_mark_seen(identity, mid, channel=channel_type)

        def cleanup(*_args):
            seen_store.cleanup_seen_msg_ids(identity, channel=channel_type)

        return loader, persist, cleanup

    def _dingtalk_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender

        app_id = str((getattr(cfg, "raw", {}) or {}).get("app_id", "") or "")
        seen_loader, seen_persist, seen_cleanup = self._seen_callbacks(app_id, "dingtalk")

        def _build_channel(cfg_, sender):
            from src.domains.runtime.im.adapters.dingtalk.channel import DingtalkChannel
            return DingtalkChannel(
                cfg_, sender, seen_loader=seen_loader, seen_persist=seen_persist,
                seen_cleanup=seen_cleanup)

        return self._channel_factory(cfg, "dingtalk", DingtalkSender, _build_channel)

    def _wecom_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.wecom.cards import CardLedger
        from src.domains.runtime.im.adapters.wecom.channel import WecomChannel
        from src.domains.runtime.im.adapters.wecom.outbound import (
            WecomAdapterApi,
            WecomReplyRegistry,
            WecomSender,
            WecomTransport,
        )
        from src.domains.runtime.im.adapters.wecom.resolvers import WecomMediaResolver

        bot_id = str(cfg.raw.get("bot_id") or cfg.raw.get("app_id") or "")
        transport = WecomTransport(bot_id)
        reply_registry = WecomReplyRegistry()
        media_resolver = WecomMediaResolver()
        card_ledger = CardLedger()

        engine = self

        def _make_sender(app_id: str, raw: dict):
            sender = WecomSender(transport, reply_registry, ledger=card_ledger)
            engine._api_overrides[app_id] = WecomAdapterApi(media_resolver.cache, sender=sender)
            engine._drop_cached_ctx(app_id)
            return sender

        seen_loader, seen_persist, seen_cleanup = self._seen_callbacks(bot_id, "wecom")

        def _build_channel(cfg_, sender):
            return WecomChannel(
                cfg_, sender, transport=transport,
                reply_registry=reply_registry, media_resolver=media_resolver,
                seen_loader=seen_loader, seen_persist=seen_persist,
                seen_cleanup=seen_cleanup)

        return self._channel_factory(cfg, "wecom", None, _build_channel,
                                     sender_factory=_make_sender)

    def _slack_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.slack.channel import SlackChannel
        from src.domains.runtime.im.adapters.slack.outbound import SlackAdapterApi, SlackClient, SlackSender
        from src.domains.runtime.im.adapters.slack.resolvers import (
            SlackMediaFetcher,
            SlackRouteRegistry,
            SlackUserResolver,
        )

        raw = dict(cfg.raw or {})
        bot_token = str(raw.get("bot_token") or raw.get("app_id") or "")
        app_token = str(raw.get("app_token") or raw.get("app_secret") or "")
        raw.update({
            "bot_token": bot_token,
            "app_token": app_token,
            "app_id": bot_token,
            "app_secret": app_token,
        })
        cfg.raw = raw

        client = SlackClient(bot_token)
        route_registry = SlackRouteRegistry()
        engine = self

        def _make_sender(app_id: str, _raw: dict):
            sender = SlackSender(client)
            media = SlackMediaFetcher(
                bot_token, http_get=lambda url, _token: client.download(url))
            users = SlackUserResolver(
                fetch=lambda uid: client.call("users.info", {"user": uid}))
            engine._api_overrides[app_id] = SlackAdapterApi(
                bot_token, client=client, sender=sender,
                route_registry=route_registry, media=media, users=users)
            engine._drop_cached_ctx(app_id)
            return sender

        seen_loader, seen_persist, seen_cleanup = self._seen_callbacks(bot_token, "slack")

        def _build_channel(cfg_, sender):
            return SlackChannel(
                cfg_, sender, route_registry=route_registry,
                seen_loader=seen_loader, seen_persist=seen_persist,
                seen_cleanup=seen_cleanup)

        return self._channel_factory(cfg, "slack", None, _build_channel,
                                     sender_factory=_make_sender)

    def _telegram_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.telegram.cards import default_ledger
        from src.domains.runtime.im.adapters.telegram.channel import TelegramChannel
        from src.domains.runtime.im.adapters.telegram.outbound import (
            TelegramAdapterApi,
            TelegramClient,
            TelegramSender,
        )
        from src.domains.runtime.im.adapters.telegram.resolvers import (
            TelegramMediaFetcher,
            TelegramRouteRegistry,
            TelegramUserResolver,
        )

        raw = dict(cfg.raw or {})
        token = str(raw.get("bot_token") or raw.get("app_id") or "")
        raw.update({"bot_token": token, "app_id": token})
        cfg.raw = raw

        app_id = str(raw.get("app_id") or "")
        db_path = self.db_path
        client = TelegramClient(token)
        route_registry = TelegramRouteRegistry()
        users = TelegramUserResolver()
        ledger = default_ledger()
        engine = self

        def _make_sender(inst_app_id: str, _raw: dict):
            sender = TelegramSender(client)
            media = TelegramMediaFetcher(client)
            engine._api_overrides[inst_app_id] = TelegramAdapterApi(
                token, client=client, sender=sender,
                route_registry=route_registry, media=media, users=users)
            engine._drop_cached_ctx(inst_app_id)
            return sender

        seen_loader, seen_persist, seen_cleanup = self._seen_callbacks(app_id, "telegram")

        def _build_channel(cfg_, sender):
            return TelegramChannel(
                cfg_, sender, client=client, route_registry=route_registry,
                users=users, ledger=ledger,
                offset_loader=_telegram_offset_loader(db_path, app_id),
                offset_persist=_telegram_offset_persist(db_path, app_id),
                seen_loader=seen_loader, seen_persist=seen_persist,
                seen_cleanup=seen_cleanup,
            )

        return self._channel_factory(cfg, "telegram", None, _build_channel,
                                     sender_factory=_make_sender)

    def _wechat_factory(self, cfg: ChannelConfig):
        from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
        from src.domains.runtime.im.adapters.wechat.media import WechatMediaUploader
        from src.domains.runtime.im.adapters.wechat.outbound import (
            WechatAdapterApi,
            WechatClient,
            WechatSender,
        )
        from src.domains.runtime.im.adapters.wechat.protocol import DEFAULT_BASE_URL
        from src.domains.runtime.im.adapters.wechat.resolvers import (
            WechatMediaFetcher,
            WechatRouteRegistry,
            WechatTypingCache,
            WechatUserResolver,
        )

        raw = dict(cfg.raw or {})
        token = str(raw.get("bot_token") or raw.get("app_secret") or "")
        base_url = str(raw.get("baseurl") or raw.get("base_url") or DEFAULT_BASE_URL)
        app_id = str(raw.get("app_id") or raw.get("ilink_bot_id") or "")
        raw.update({"bot_token": token, "app_id": app_id, "baseurl": base_url})
        cfg.raw = raw

        db_path = self.db_path
        client = WechatClient(token, base_url=base_url)
        route_registry = WechatRouteRegistry()
        users = WechatUserResolver()
        typing = WechatTypingCache()
        uploader = WechatMediaUploader(client)
        media = WechatMediaFetcher(client, uploader)
        engine = self

        def _make_sender(inst_app_id: str, _raw: dict):
            sender = WechatSender(client, routes=route_registry, users=users,
                                  typing=typing, uploader=uploader,
                                  metrics=engine._metrics)
            engine._api_overrides[inst_app_id] = WechatAdapterApi(
                token, client=client, sender=sender, routes=route_registry,
                users=users, media=media, metrics=engine._metrics)
            engine._drop_cached_ctx(inst_app_id)
            return sender

        seen_loader, seen_persist, seen_cleanup = self._seen_callbacks(app_id, "wechat")

        def _build_channel(cfg_, sender):
            return WechatChannel(
                cfg_, sender, client=client, route_registry=route_registry,
                users=users, metrics=engine._metrics,
                health=engine.health_tracker,
                cursor_loader=_wechat_cursor_loader(db_path, app_id),
                cursor_persist=_wechat_cursor_persist(db_path, app_id),
                seen_loader=seen_loader, seen_persist=seen_persist,
                seen_cleanup=seen_cleanup,
            )

        return self._channel_factory(cfg, "wechat", None, _build_channel,
                                     sender_factory=_make_sender)

    def _channel_factory(self, cfg: ChannelConfig, channel_type: str,
                         sender_cls, build_channel, sender_factory=None):
        app_id = str(cfg.raw.get("app_id", ""))
        self._prune_built_apps()
        if app_id and app_id in self._built_apps:
            return None
        inst = _lookup_installation_by_app_sync(self.db_path, app_id)
        if inst is None:
            inst = {
                "installation_id": app_id, "scope": cfg.scope.value,
                "owner_user_id": "", "repo_key": "",
                "config": dict(cfg.raw), "status": "active",
            }
        else:
            scope = cfg.scope.value or inst.get("scope", "user")
            inst = dict(inst)
            inst["scope"] = scope
            if scope == "repo" and not inst.get("repo_key"):
                inst["repo_key"] = ""
        self._built_apps[app_id] = str(cfg.installation_id)

        engine = self
        installation_view = Installation(
            installation_id=str(inst["installation_id"]),
            channel_type=channel_type,
            scope=Scope(str(inst.get("scope", "user"))),
            owner_user_id=str(inst.get("owner_user_id", "")),
            repo_key=str(inst.get("repo_key", "")),
        )

        async def installations(msg: InboundMessage) -> Installation:
            return installation_view

        async def identity(inst_view: Installation, msg: InboundMessage) -> Identity:
            user_id = await asyncio.to_thread(
                _lookup_user_sync, engine.db_path, inst_view.installation_id,
                msg.source.sender_id, inst_view.channel_type)
            return Identity(user_id=user_id, unbound=not user_id)

        bind_fail_counts: dict[str, int] = {}

        def _sender_key(msg: InboundMessage) -> str:
            return str(msg.source.sender_id or msg.source.sender_stable_id or "")

        def _record_bind_failure(msg: InboundMessage) -> int:
            key = _sender_key(msg)
            count = bind_fail_counts.get(key, 0) + 1
            bind_fail_counts[key] = count
            return count

        async def identity_bind(inst_view: Installation, msg: InboundMessage) -> bool:
            text = (msg.command_text or msg.text or "").strip().lower()
            chat_id = msg.source.chat_id
            group = msg.source.chat_type == ChatType.GROUP
            if text in _HELP_WORDS:
                await _reply_text(chat_id, _unbound_help_text(inst_view.channel_type))
                return True
            if text in _WHOAMI_WORDS:
                await _reply_text(
                    chat_id,
                    "你当前还没有绑定 grape 账号。点「绑定我」或回复 /绑定 来绑定。")
                return True
            if text in _BIND_CANCEL_WORDS:
                await _reply_text(chat_id, "已取消绑定。需要时再点「绑定我」或回复 /绑定。")
                return True
            if text in _BIND_CONFIRM_WORDS:
                user_id = await asyncio.to_thread(
                    _bind_identity_sync, engine.db_path, inst_view.installation_id,
                    inst_view.scope, inst_view.owner_user_id, msg.source.sender_id,
                    msg.source.sender_stable_id)
                if not user_id:
                    reason = _classify_bind_failure(inst_view, msg)
                    fail_count = (_record_bind_failure(msg)
                                  if reason == "db_error" else 1)
                    await _reply_text(
                        chat_id,
                        bind_failure_text(inst_view.channel_type, reason, fail_count))
                    return True
                bind_fail_counts.pop(_sender_key(msg), None)
                label = await asyncio.to_thread(_account_label_sync, user_id)
                await _reply_text(
                    chat_id,
                    f"✅ 已绑定：你的{_channel_label(inst_view.channel_type)}账号现在是 grape 用户 {label}。"
                    "再发一条消息即可开始使用。")
                return True
            if text not in _BIND_WORDS:
                return False
            if inst_view.scope != "user" or not str(inst_view.owner_user_id):
                reason = _classify_bind_failure(inst_view, msg)
                await _reply_text(
                    chat_id,
                    bind_failure_text(inst_view.channel_type, reason))
                return True
            label = await asyncio.to_thread(
                _account_label_sync, str(inst_view.owner_user_id))
            card = _bind_confirm_card(label, group=group,
                                      channel_type=inst_view.channel_type)
            sent = ""
            if inst_view.channel_type == "feishu":
                sent = await _send_card(chat_id, "确认绑定这个账号？", raw_card=card,
                                        kind="card")
            if not sent:
                await _reply_text(
                    chat_id,
                    f"将把你的账号绑定为 grape 用户 {label}。\n"
                    "回复「确认绑定」完成，回复「取消绑定」放弃。")
            return True

        async def _send_card(chat_id: str, text: str, msg_id: str = "",
                             title: str = "DevOps Bot", template: str = "blue",
                             raw_card: dict | None = None, target_user: str = "",
                             kind: str = "", update_multi: bool = False, **_kw) -> str:
            ctx, api = engine._ctx_for(inst)
            if api is None:
                return ""

            _on_unreachable = engine._metrics.record_unreachable

            try:
                if raw_card is not None:
                    if not msg_id:
                        _raw_sender = getattr(api, "send_card_raw_to_chat", None)
                        if _raw_sender is not None:
                            return await _raw_sender(ctx, chat_id, raw_card,
                                                     fallback_open_id=target_user)
                        _inst_id = str((inst or {}).get("installation_id") or (inst or {}).get("id") or "")
                        _lookup = getattr(getattr(engine, "supervisor", None), "channel_for", None)
                        _channel = _lookup(_inst_id) if _lookup is not None else None
                        if _channel is not None:
                            from src.domains.runtime.im.channel.message import OutboundMessage
                            _res = await _channel.send(OutboundMessage(
                                chat_id=chat_id, text=text or "",
                                metadata={"raw_card": raw_card, "kind": kind or "card"}))
                            if getattr(_res, "ok", False):
                                return getattr(_res, "message_id", "") or "ok"
                            log.warning(f"im engine proactive card via sender failed: "
                                        f"{getattr(_res, 'error', '')}")
                            return ""
                        _fallback = getattr(api, "send_card_to_chat", None)
                        if _fallback is not None:
                            return await _fallback(ctx, chat_id, text, fallback_open_id=target_user,
                                                   title=title, template=template,
                                                   on_unreachable=_on_unreachable)
                        return ""
                    return "ok" if await legacy_send_card_reply(ctx, api, msg_id, raw_card) else ""
                if target_user and not chat_id:
                    _f = getattr(api, "send_text_to_user", None)
                    return await _f(ctx, target_user, text) if _f is not None else ""
                if msg_id and kind == "text":
                    _f = getattr(api, "reply_text", None)
                    return await _f(ctx, msg_id, text) if _f is not None else ""
                if msg_id:
                    _f = getattr(api, "reply_card", None)
                    return (await _f(ctx, msg_id, text, title=title, template=template)
                            if _f is not None else "")
                _f = getattr(api, "send_card_to_chat", None)
                if _f is not None:
                    return await _f(ctx, chat_id, text, fallback_open_id=target_user,
                                    title=title, template=template,
                                    on_unreachable=_on_unreachable)
                _inst_id2 = str((inst or {}).get("installation_id") or (inst or {}).get("id") or "")
                _lookup2 = getattr(getattr(engine, "supervisor", None), "channel_for", None)
                _channel2 = _lookup2(_inst_id2) if _lookup2 is not None else None
                if _channel2 is not None:
                    from src.domains.runtime.im.channel.message import OutboundMessage
                    _res2 = await _channel2.send(OutboundMessage(chat_id=chat_id, text=text,
                                                                 metadata={"kind": kind or "card"}))
                    return (getattr(_res2, "message_id", "") or "ok") if getattr(_res2, "ok", False) else ""
                return ""
            except Exception as e:
                log.warning("im engine deliver failed: %s", e)
                return ""

        async def _reply_text(chat_id: str, text: str, **kw):
            kw.setdefault("kind", "text")
            return await _send_card(chat_id, text, **kw)

        async def _reply_card(chat_id: str, text: str, **kw):
            return await _send_card(chat_id, text, **kw)

        async def unbound_card(msg: InboundMessage) -> None:
            group = msg.source.chat_type == ChatType.GROUP
            text = binding_guide_text(channel_type, group=group)
            if channel_type == "feishu":
                card = _binding_guide_card(text)
                sent = await _send_card(msg.source.chat_id, text, raw_card=card,
                                       kind="card")
                if sent:
                    return
            await replier.send_binding_card(msg)

        if sender_factory is not None:
            sender = sender_factory(app_id, cfg.raw)
        elif channel_type == "dingtalk":
            from src.domains.runtime.im.adapters.dingtalk.outbound import (
                DingtalkAdapterApi, DingtalkRobotApi,
                send_action_card_with_fallback, send_markdown_with_fallback,
                send_text_with_fallback,
            )

            _robot = DingtalkRobotApi(app_id, str(cfg.raw.get("app_secret", "")))
            engine._api_overrides[app_id] = DingtalkAdapterApi(
                app_id, str(cfg.raw.get("app_secret", "")))
            engine._drop_cached_ctx(app_id)

            async def _dt_text(chat_id: str, text: str, **kw):
                return await send_text_with_fallback(chat_id, text, robot=_robot)

            async def _dt_md(chat_id: str, text: str, chunk_marker: str = "", **kw):
                return await send_markdown_with_fallback(
                    chat_id, text, chunk_marker=chunk_marker, robot=_robot)

            async def _dt_action(chat_id: str, title: str, text: str,
                                 btns: list | None = None, **kw):
                return await send_action_card_with_fallback(
                    chat_id, title, text, btns=btns or [], robot=_robot)

            _card_mode, _tpl = dingtalk_card_mode(cfg.raw)
            _card_client = None
            if _card_mode == "interactive":
                from src.domains.runtime.im.adapters.dingtalk.cards import DingtalkCardClient
                _card_client = DingtalkCardClient(app_id, str(cfg.raw.get("app_secret", "")))
            sender = sender_cls(_dt_text, _dt_md, _dt_action, card_mode=_card_mode,
                                card_template_id=_tpl, card_client=_card_client)
        else:
            sender = sender_cls(_reply_text, _reply_card)
        sender = CountingSender(sender, engine._metrics)
        replier = Replier(sender)
        engine._repliers[app_id] = (replier, channel_type)

        if channel_type == "feishu":
            bindings = engine._bindings
        else:
            bindings = _TypedBindingStore(engine._bindings, channel_type)
        dedup = engine._dedup

        async def append_message(session: SessionBinding, msg: InboundMessage) -> bool:
            return await asyncio.to_thread(
                _append_message_sync, engine.db_path,
                session.installation_id, msg)

        def parse_command(text: str) -> Optional[dict]:
            text = (text or "").strip()
            if text.startswith("/"):
                return {"kind": "command", "text": text}
            if text.isdigit():
                return {"kind": "selection", "num": text}
            return None

        async def apply_command(cmd: dict, inst_view: Installation,
                                session: SessionBinding, msg: InboundMessage):
            ctx, api = engine._ctx_for(inst)
            chat_id = msg.source.chat_id
            msg_id = _reply_msg_id(msg)
            eg = engine._handler_arg(inst, ctx, api, msg)
            if cmd.get("kind") == "selection":
                getter = engine._get_pending_selection or engine._legacy_get_pending_selection()
                pending = getter(chat_id)
                log.info(f"[selection] num={cmd.get('num')} "
                         f"pending={'found' if pending else 'NONE'} chat={chat_id[-12:]}")
                if pending:
                    handler = engine._handle_selection or engine._legacy_handle_selection()
                    await handler(ctx, eg, chat_id, msg_id, cmd.get("num", ""), pending)
                    return None
                await engine._dispatch_agent(inst, msg)
                return None
            text = str(cmd.get("text", ""))
            _ident = text.strip().lower()
            if _ident in _WHOAMI_WORDS or _ident in _BIND_WORDS or _ident in _BIND_CONFIRM_WORDS:
                uid = await asyncio.to_thread(
                    _lookup_user_sync, engine.db_path, inst_view.installation_id,
                    msg.source.sender_id, inst_view.channel_type)
                if uid:
                    label = await asyncio.to_thread(_account_label_sync, uid)
                    await _reply_text(chat_id, f"你已经绑定为 grape 用户 {label}，无需再绑定。")
                else:
                    await _reply_text(chat_id, "你当前还没有绑定 grape 账号，请点「绑定我」。")
                return None
            fn = engine._process_command or engine._legacy_process_command()
            _ctype = msg.source.channel_type
            try:
                from src.kernel.owner_db import db_pair
                legacy_db, _ = db_pair("runtime")
            except Exception:
                legacy_db = None
            _chat_type = msg.source.chat_type
            _kw: dict = {
                "account": ctx.app_id, "msg_id": msg_id,
                "sender_open_id": msg.source.sender_id,
                "card_value": _card_value_of(msg), "action_token": _action_token_of(msg),
                "channel_type": str(getattr(_ctype, "value", _ctype) or ""),
            }
            if _accepts_kwarg(fn, "chat_type"):
                _kw["chat_type"] = str(getattr(_chat_type, "value", _chat_type) or "")
            result = await fn(
                ctx, eg, text, chat_id, msg.source.sender_id, legacy_db, **_kw)
            if result:
                await eg.reply_text(ctx, msg_id, result)
            return None

        def _card_value_of(msg: InboundMessage) -> Optional[dict]:
            return _raw_card_context(msg)[1]

        def _action_token_of(msg: InboundMessage) -> str:
            return _raw_card_context(msg)[2]

        async def agent_run(route, messages) -> None:
            for m in messages or []:
                try:
                    await engine._dispatch_agent(inst, m)
                except Exception as e:
                    log.warning("im engine agent_run failed: %r", e)

        async def add_reaction(msg: InboundMessage) -> None:
            ctx, api = engine._ctx_for(inst)
            if api is None:
                return
            eg = engine._handler_arg(inst, ctx, api, msg)
            try:
                await eg.add_reaction(ctx, msg.message_id or msg.event_id, "OK")
            except Exception as e:
                log.warning("im engine add_reaction failed: %s", e)

        router = Router(
            installations=installations,
            identity=identity,
            identity_bind=identity_bind,
            bindings=bindings,
            dedup=dedup,
            replier=replier,
            unbound_card=unbound_card,
            append_message=append_message,
            parse_command=parse_command,
            apply_command=apply_command,
            agent_run=agent_run,
            add_reaction=add_reaction,
        )

        router_handle = router.handle

        async def _counting_inbound(ctx, msg):
            engine._metrics.record_received()
            return await router_handle(ctx, msg)

        cfg.inbound_handler = _counting_inbound
        if self._channel_builder is not None:
            return self._channel_builder(cfg, sender)
        return build_channel(cfg, sender)



async def start_im_engine(db_path: Optional[str] = None) -> Optional[ImEngine]:
    try:
        path = db_path or default_db_path()
        engine = ImEngine(path)
        await engine.start()
        set_current_engine(engine)
        return engine
    except Exception as e:
        log.warning("IM engine start failed: %s", e)
        return None


__all__ = [
    "ImEngine", "engine_mode", "egress_mode", "start_im_engine", "run_startup_migration",
    "default_db_path", "SqliteDedupStore", "SqliteBindingStore",
    "set_current_engine", "get_current_engine",
    "MODE_WATCH_INTERVAL", "ENGINE_ENV",
    "EGRESS_ENV", "EGRESS_MODE_FILE_ENV", "feishu_api", "get_active_installation",
    "sync_installation", "revoke_installation",
]
