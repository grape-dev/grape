import asyncio
import contextlib
import importlib
import sqlite3
import threading

import pytest

from src.kernel.engine_uid import derive_engine_uid
from src.domains.runtime.schema_ddl import (
    _AGENT_RUNTIMES_DDL, _RUNTIME_CREDENTIALS_DDL, _RUNTIME_CREDENTIAL_REPOS_DDL)


UID_HERMES = derive_engine_uid("", "hermes", "global", "", "")
UID_OPENCODE = derive_engine_uid("", "opencode", "global", "", "")

_CHAT_SESSION_UID = """
CREATE TABLE chat_agent_session (
    id TEXT PRIMARY KEY,
    user_id INTEGER DEFAULT 0,
    repo_key TEXT DEFAULT '',
    runtime_id INTEGER DEFAULT 0,
    engine_uid VARCHAR(36) DEFAULT '',
    skill TEXT DEFAULT '',
    skill_id INTEGER DEFAULT 0,
    im_app_id TEXT DEFAULT '',
    im_app_secret TEXT DEFAULT '',
    im_provider TEXT DEFAULT '',
    status TEXT DEFAULT 'idle',
    created_at TEXT DEFAULT '',
    last_active_at TEXT DEFAULT ''
)
"""

_ENGINE_CAPS = """
CREATE TABLE engine_capabilities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id INTEGER NOT NULL,
    tag TEXT NOT NULL,
    max_concurrent INTEGER DEFAULT 1,
    priority INTEGER DEFAULT 50,
    enabled INTEGER DEFAULT 1,
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    UNIQUE(runtime_id, tag)
)
"""

_DETACH_LOG = """
CREATE TABLE scene_engine_detach_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_row_id INTEGER DEFAULT 0,
    scene_id TEXT DEFAULT '',
    node_tag TEXT DEFAULT '',
    runtime_id INTEGER DEFAULT 0,
    runtime_name TEXT DEFAULT '',
    detached_at TEXT DEFAULT '',
    rebound_at TEXT DEFAULT '',
    repo_key TEXT DEFAULT '',
    affected_autopilot_tasks TEXT DEFAULT ''
)
"""


def _db_with_runtimes(uid: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(_AGENT_RUNTIMES_DDL)
    conn.execute(_RUNTIME_CREDENTIALS_DDL)
    conn.execute(_RUNTIME_CREDENTIAL_REPOS_DDL)
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN alias TEXT DEFAULT ''")
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN scene_tags TEXT DEFAULT ''")
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN org_id INTEGER DEFAULT 0")
    if not uid:
        conn.execute("ALTER TABLE agent_runtimes DROP COLUMN engine_uid")
    if uid:
        conn.execute("INSERT INTO agent_runtimes (credential_id, name, version, status, healthy, installed, engine_uid) "
                     "VALUES (0, 'opencode', '1.0', 'online', 1, 1, ?)", (UID_OPENCODE,))
        conn.execute("INSERT INTO agent_runtimes (credential_id, name, version, scope, owner_id, status, healthy, installed, engine_uid) "
                     "VALUES (1, 'hermes', '1.0', 'user', '7', 'online', 1, 1, ?)", (UID_HERMES,))
    else:
        conn.execute("INSERT INTO agent_runtimes (credential_id, name, version, status, healthy, installed) "
                     "VALUES (0, 'opencode', '1.0', 'online', 1, 1)")
        conn.execute("INSERT INTO agent_runtimes (credential_id, name, version, scope, owner_id, status, healthy, installed) "
                     "VALUES (1, 'hermes', '1.0', 'user', '7', 'online', 1, 1)")
    conn.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
                 "VALUES ('th-dev1', 'dev1', 'dev-1', 'user', '1', 'alice', 'active')")
    conn.execute(_ENGINE_CAPS)
    conn.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (1, 'all', 1), (2, 'all', 1)")
    conn.commit()
    return conn


class _PctCursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=None):
        return self._cur.execute(sql.replace("%s", "?"), params or ())

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _patch_db(monkeypatch, conn):
    sm = importlib.import_module("src.session_manager")
    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", lock, raising=True)
    dr = importlib.import_module("src.kernel.db_registry")

    @contextlib.contextmanager
    def _ctx(domain):
        c = conn.cursor()
        try:
            yield _PctCursor(c)
        finally:
            c.close()

    monkeypatch.setattr(dr, "cursor", _ctx, raising=True)
    return sm



class TestChatConfigGetUid:
    def test_backends_and_selected_engine_carry_uid(self, tmp_path, monkeypatch):
        conn = _db_with_runtimes(uid=True)
        conn.execute(_CHAT_SESSION_UID)
        conn.execute("INSERT INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid) "
                     "VALUES ('sess-cfg-1', 1, '', 1, ?)", (UID_OPENCODE,))
        conn.commit()
        _patch_db(monkeypatch, conn)
        chat = importlib.import_module("src.domains.runtime.routes.chat")
        d = chat.get_chat_config(user={"id": 1, "username": "alice"}, repo="")
        backs = d.get("_backends") or []
        assert backs, "引擎列表不应为空"
        by_name = {b["name"]: b for b in backs}
        assert by_name["opencode"].get("engine_uid") == UID_OPENCODE
        _hermes = next(b for b in backs if b["scope"] == "user")
        assert _hermes.get("engine_uid") == UID_HERMES
        sel = d.get("selectedEngine") or {}
        assert sel.get("engine_uid") == UID_OPENCODE

    def test_selected_engine_pointer_outside_candidates_carries_uid(self, tmp_path, monkeypatch):
        conn = _db_with_runtimes(uid=True)
        conn.execute(_CHAT_SESSION_UID)
        conn.execute("INSERT INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid) "
                     "VALUES ('sess-cfg-1', 1, '', 2, ?)", (UID_HERMES,))
        conn.commit()
        _patch_db(monkeypatch, conn)
        chat = importlib.import_module("src.domains.runtime.routes.chat")
        cfg = {"runtime_id": 2, "backend": "hermes"}
        sel = chat._chat_selected_engine(cfg, [])
        assert sel and sel.get("runtime_id") == 2
        assert sel.get("engine_uid") == UID_HERMES

    def test_legacy_db_missing_uid_column_degrades(self, tmp_path, monkeypatch):
        conn = _db_with_runtimes(uid=False)
        conn.execute(_CHAT_SESSION_UID.replace("    engine_uid VARCHAR(36) DEFAULT '',\n", ""))
        conn.execute("INSERT INTO chat_agent_session (id, user_id, repo_key, runtime_id) "
                     "VALUES ('sess-cfg-1', 1, '', 1)")
        conn.commit()
        _patch_db(monkeypatch, conn)
        chat = importlib.import_module("src.domains.runtime.routes.chat")
        d = chat.get_chat_config(user={"id": 1, "username": "alice"}, repo="")
        backs = d.get("_backends") or []
        assert backs, "旧库缺 uid 列：引擎列表不塌"
        assert all((b.get("engine_uid") or "") == "" for b in backs)
        sel = d.get("selectedEngine") or {}
        assert sel.get("runtime_id") == 1 and sel.get("engine_uid") == ""



class TestChatConfigPutUid:
    def _run(self, monkeypatch, body, uid_to_rid):
        chat = importlib.import_module("src.domains.runtime.routes.chat")
        udb = importlib.import_module("src.domains.mgmt.user.db")
        monkeypatch.setattr(chat, "_get_chat_config", lambda uid: {
            "backend": "x", "runtime_id": 7, "skill": "", "skill_id": 0,
            "im_app_id": "", "im_app_secret": "", "im_provider": "", "engine_uid": "",
        }, raising=True)
        captured = {}

        def _set(uid, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(chat, "_set_chat_config", _set, raising=True)
        monkeypatch.setattr(udb, "get_runtime_id_by_engine_uid", lambda u: uid_to_rid.get(u), raising=True)
        es = importlib.import_module("src.domains.runtime.engine.engine_select")
        monkeypatch.setattr(es, "engine_allows_role", lambda rid, at: True, raising=True)
        from types import SimpleNamespace as _NS
        _req = _NS(client=_NS(host="127.0.0.1"), headers={}, query_params={})
        asyncio.run(chat.update_chat_config(body=body, request=_req, user={"id": 1, "username": "alice"}, repo=""))
        return captured

    def test_valid_uid_overrides_runtime_id(self, monkeypatch):
        captured = self._run(monkeypatch, {"backend": "x", "engine_uid": UID_OPENCODE, "runtime_id": 7},
                             {UID_OPENCODE: 9})
        assert captured.get("runtime_id") == 9, "uid 有效可解析 → uid 优先覆盖 runtime_id"

    def test_invalid_uid_falls_back_to_runtime_id(self, monkeypatch):
        captured = self._run(monkeypatch, {"backend": "x", "engine_uid": "not-a-uid", "runtime_id": 7}, {})
        assert captured.get("runtime_id") == 7, "uid 非法 → 回退 body.runtime_id"

    def test_stale_uid_falls_back_to_runtime_id(self, monkeypatch):
        captured = self._run(monkeypatch, {"backend": "x", "engine_uid": UID_HERMES, "runtime_id": 7},
                             {UID_HERMES: None})
        assert captured.get("runtime_id") == 7, "uid 失效（不可解析）→ 回退 body.runtime_id"

    def test_uid_only_no_fallback_keeps_backend_resolution(self, monkeypatch):
        captured = self._run(monkeypatch, {"backend": "x", "engine_uid": UID_HERMES}, {UID_HERMES: None})
        assert "runtime_id" not in captured



class TestTraceTaskItemUid:
    def test_task_item_carries_engine_uid(self, monkeypatch):
        conn = _db_with_runtimes(uid=True)
        _patch_db(monkeypatch, conn)
        trace = importlib.import_module("src.domains.insight.observability.trace")
        item = trace._task_item({"id": "t1", "agent_type": "coding", "status": "completed",
                                 "runtime_id": 1, "created_at": "", "started_at": "", "completed_at": ""},
                                {}, [], False)
        assert item["engine_uid"] == UID_OPENCODE
        assert item["runtime_id"] == 1

    def test_task_item_missing_column_degrades_empty(self, monkeypatch):
        conn = _db_with_runtimes(uid=False)
        _patch_db(monkeypatch, conn)
        trace = importlib.import_module("src.domains.insight.observability.trace")
        item = trace._task_item({"id": "t1", "agent_type": "coding", "status": "completed",
                                 "runtime_id": 1, "created_at": "", "started_at": "", "completed_at": ""},
                                {}, [], False)
        assert item["engine_uid"] == ""


def _force_single_db(monkeypatch):
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "0")
    monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)



class TestDetachedEngineHintsUid:
    def test_hints_carry_engine_uid(self, monkeypatch):
        _force_single_db(monkeypatch)
        conn = _db_with_runtimes(uid=True)
        conn.execute(_DETACH_LOG)
        conn.execute("INSERT INTO scene_engine_detach_log (scene_row_id, scene_id, node_tag, runtime_id, runtime_name) "
                     "VALUES (11, 'sc-1', 'coding', 1, 'opencode')")
        conn.commit()
        _patch_db(monkeypatch, conn)
        es = importlib.import_module("src.domains.runtime.engine.engine_select")
        res = es.get_detached_engine_hints(scene_row_id=11)
        hints = res["hints"]
        assert res["degraded"] is False
        assert hints and hints[0].get("runtime_id") == 1
        assert hints[0].get("engine_uid") == UID_OPENCODE

    def test_hints_missing_column_degrades_empty(self, monkeypatch):
        _force_single_db(monkeypatch)
        conn = _db_with_runtimes(uid=False)
        conn.execute(_DETACH_LOG)
        conn.execute("INSERT INTO scene_engine_detach_log (scene_row_id, scene_id, node_tag, runtime_id, runtime_name) "
                     "VALUES (11, 'sc-1', 'coding', 1, 'opencode')")
        conn.commit()
        _patch_db(monkeypatch, conn)
        es = importlib.import_module("src.domains.runtime.engine.engine_select")
        res = es.get_detached_engine_hints(scene_row_id=11)
        hints = res["hints"]
        assert res["degraded"] is False
        assert hints and hints[0].get("engine_uid") == ""
