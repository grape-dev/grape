import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock, get_chat_config, set_chat_config

R_WORKER_GLOBAL = 901
R_LOCAL_DIRECT = 902
R_USER_WORKER = 903
C_WORKER_GLOBAL = 9001
C_USER_WORKER = 9002


def _seed_runtimes():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (C_WORKER_GLOBAL, C_USER_WORKER))
        c.execute("INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, device_name, scope, owner_id, owner_name, status) VALUES (?,?,?,?,?,?,?,?)",
                  (C_WORKER_GLOBAL, "h1", "cred-shared", "worker-123249", "global", "", "", "active"))
        c.execute("INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, device_name, scope, owner_id, owner_name, status) VALUES (?,?,?,?,?,?,?,?)",
                  (C_USER_WORKER, "h2", "cred-user-44", "worker-44", "user", "44", "younger_eric", "active"))
        for rid, cid, scope, status in [
            (R_WORKER_GLOBAL, C_WORKER_GLOBAL, "global", "online"),
            (R_LOCAL_DIRECT, 0, "global", "offline"),
            (R_USER_WORKER, C_USER_WORKER, "user", "online"),
        ]:
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
            c.execute(
                "INSERT OR REPLACE INTO agent_runtimes (id, credential_id, name, installed, healthy, status, scope, owner_id, last_seen_at) VALUES (?,?,?,1,1,?,?,?,datetime('now'))",
                (rid, cid, "opencode", status, scope, "44" if scope == "user" else ""))
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (rid,))
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)", (rid,))
        c.execute("DELETE FROM agent_runtimes WHERE lower(name)='opencode' AND scope='global' AND id NOT IN (?,?)",
                  (R_WORKER_GLOBAL, R_LOCAL_DIRECT))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        for rid in (R_WORKER_GLOBAL, R_LOCAL_DIRECT, R_USER_WORKER):
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (rid,))
        for cid in (C_WORKER_GLOBAL, C_USER_WORKER):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM chat_agent_session WHERE id LIKE 'sess-cfg-%'")
        db.commit()


def _cfg_runtime_id(user_id):
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM chat_agent_session WHERE id=?", (f"sess-cfg-{user_id}",)).fetchone()
        return row[0] if row else None


def test_bare_engine_name_resolves_to_local_direct():
    _seed_runtimes()
    set_chat_config(44, backend="opencode")
    assert _cfg_runtime_id(44) == R_LOCAL_DIRECT
    _clean()


def test_bare_engine_name_queue_remote_resolves_to_worker(monkeypatch):
    monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
    _seed_runtimes()
    set_chat_config(44, backend="opencode")
    rid = _cfg_runtime_id(44)
    assert rid == R_WORKER_GLOBAL, f"queue_remote 下裸名应解析到远端 worker，实际 {rid}"
    _clean()


def test_instance_name_resolves_to_personal_worker():
    _seed_runtimes()
    set_chat_config(44, backend="opencode-worker-44")
    assert _cfg_runtime_id(44) == R_USER_WORKER
    _clean()


def test_unknown_backend_does_not_crash():
    _seed_runtimes()
    set_chat_config(44, backend="unknown-xyz")
    rid = _cfg_runtime_id(44)
    assert rid in (0, None) or rid != R_WORKER_GLOBAL
    _clean()


def test_local_direct_is_direct_mode():
    _seed_runtimes()
    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    assert runtime_execution_kind(R_LOCAL_DIRECT) == EXEC_MODE_DIRECT
    _clean()


def test_dirty_worker_config_reverted_to_local_direct():
    _seed_runtimes()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, created_at, last_active_at) VALUES ('sess-cfg-44', 44, '', ?, datetime('now'), datetime('now'))",
            (R_WORKER_GLOBAL,))
        db.commit()
    from src.api.db_setup import _cleanup_chat_shared_worker_runtime
    _cleanup_chat_shared_worker_runtime()
    assert _cfg_runtime_id(44) == R_LOCAL_DIRECT
    _clean()


def test_unconfigured_user_materializes_default():
    _seed_runtimes()
    cfg = get_chat_config(55)
    assert _cfg_runtime_id(55) == R_LOCAL_DIRECT
    assert cfg.get("runtime_id") == R_LOCAL_DIRECT
    assert cfg["bound"] is True
    assert cfg["reason"] == ""
    _clean()


def test_unconfigured_user_without_engine_stays_unbound(monkeypatch):
    from src.domains.runtime.engine import engine_select
    monkeypatch.setattr(engine_select, "resolve_local_engine", lambda *a, **kw: None)
    cfg = get_chat_config(56)
    assert cfg.get("runtime_id") == 0
    assert cfg["bound"] is False
    assert cfg["reason"] == "unbound"
    assert cfg["plugins"] == []
