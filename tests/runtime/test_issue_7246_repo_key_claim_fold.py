import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel.repo_key import repo_key_claim_fold
from src.domains.runtime.engine.service import (
    _claim_candidate_sql,
    _claim_candidates_fifo,
    _claim_repo_match,
    _engine_scope_ok,
)
from src.domains.runtime.engine.engine_select import _selector_scope_blocks, _member_scope
from src.domains.runtime.engine.queue_starve import _scope_covers

_PREFIX = "t7246-"


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_PREFIX + "%",))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + "%",))
            c.execute(
                "DELETE FROM grape_t_runtime_credential_repos WHERE credential_id IN "
                "(SELECT id FROM runtime_credentials WHERE name LIKE ?)", (_PREFIX + "%",)
            )
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (_PREFIX + "%",))
            db.commit()

    _purge()
    yield
    _purge()


def _mk_cred(suffix, *, scope="repo", owner_id="", owner_name="alice", repo_key=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(name, device_name, scope, owner_id, owner_name, repo_key, token_hash, "
            "cred_type, platform, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_PREFIX + suffix, "dev-" + suffix, scope, owner_id, owner_name, repo_key,
             "h" + suffix, "pat", "gitcode", "active"),
        )
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_engine(suffix, credential_id, tags=("coding",)):
    import datetime as _dt
    _fresh = _dt.datetime.now(_dt.timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, status, credential_id, healthy, installed, "
            "last_seen_at) VALUES (?,?,?,?,?,?)",
            (_PREFIX + suffix, "online", int(credential_id), 1, 1, _fresh),
        )
        rid = int(c.lastrowid)
        for t in tags:
            c.execute(
                "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) "
                "VALUES (?,?,1)", (rid, t))
        db.commit()
    return rid


def _bind(cid, key, seq=0):
    import uuid
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO grape_t_runtime_credential_repos "
            "(id, credential_id, repo_key, seq) VALUES (?,?,?,?)",
            (uuid.uuid4().hex, int(cid), key, seq),
        )
        db.commit()


def _mk_task(suffix, repo_key, event_seq):
    tid = _PREFIX + suffix
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, pool_tag, status, prompt, created_at) "
            "VALUES (?,?,0,?,?,?,?,'queued','x', datetime('now'))",
            (tid, "sess-7246-" + suffix, event_seq, repo_key, "coding", "coding"),
        )
        db.commit()
    return tid


def test_claim_fold_matches_sqlite_lower_ascii_only():
    raw = "GitCode:Äcme/Repo"
    with db_lock:
        lowered = db.cursor().execute("SELECT LOWER(?)", (raw,)).fetchone()[0]
    assert repo_key_claim_fold(raw) == lowered == "gitcode:Äcme/repo"


def test_claim_repo_match_folds_candidates():
    ph, args = _claim_repo_match(["gitcode:Acme/Repo", "acme/repo"])
    assert "acme/repo" in args
    assert "gitcode:acme/repo" in args
    assert all(a == repo_key_claim_fold(a) for a in args)
    assert len(args) == len(set(args))
    assert ph == ",".join(["?"] * len(args))


@pytest.mark.parametrize("task_repo,bound_repo", [
    ("gitcode:Acme/Repo", "gitcode:acme/repo"),
    ("gitcode:acme/repo", "gitcode:Acme/Repo"),
    ("Acme/Repo", "gitcode:acme/repo"),
])
def test_claim_sql_matches_case_variants(task_repo, bound_repo):
    tid = _mk_task("sql-" + str(abs(hash((task_repo, bound_repo))) % 100000),
                   task_repo, 724600 + abs(hash((task_repo, bound_repo))) % 1000)
    with db_lock:
        c = db.cursor()
        sql, params = _claim_candidate_sql(
            "coding", "repo", "acme/repo", "alice", c, "", "", 10, repos=(bound_repo,))
        assert tid in [r[0] for r in (c.execute(sql, tuple(params)).fetchall() or [])]
        assert tid in _claim_candidates_fifo(
            c, "coding", "repo", "acme/repo", "alice", "", 10, repos=(bound_repo,))


def test_preview_and_claim_agree_on_mixed_case():
    cid = _mk_cred("judge", owner_id="Acme/Repo", repo_key="gitcode:Acme/Repo")
    rid = _mk_engine("judge", cid)
    hit = _mk_task("judge-hit", "gitcode:acme/repo", 724601)
    _mk_task("judge-miss", "gitcode:other/repo", 724602)
    m = {"credential_id": cid, "scope": "repo", "owner_id": "Acme/Repo"}

    with db_lock:
        c = db.cursor()
        sql, params = _claim_candidate_sql(
            "coding", "repo", "Acme/Repo", "alice", c, "", "", 10,
            repos=("gitcode:Acme/Repo",))
        claimed = {r[0] for r in (c.execute(sql, tuple(params)).fetchall() or [])}
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/repo") is True
        assert _engine_scope_ok(c, rid, repo_key="gitcode:other/repo") is False

    assert _selector_scope_blocks(m, repo_key="gitcode:acme/repo") is False
    assert _selector_scope_blocks(m, repo_key="gitcode:other/repo") is True
    assert _scope_covers("repo", "Acme/Repo", "", "gitcode:acme/repo", 0) is True
    assert _scope_covers("repo", "Acme/Repo", "", "gitcode:other/repo", 0) is False
    assert claimed == {hit}


def test_query_engines_preview_matches_claim_on_mixed_case():
    from src.domains.runtime.engine.engine_select import query_engines

    cid = _mk_cred("preview", owner_id="Acme/Repo", repo_key="gitcode:Acme/Repo")
    rid = _mk_engine("preview", cid)

    hit = query_engines("gitcode:acme/repo", "repo", agent_type="coding", username="alice")
    assert rid in [e["runtime_id"] for e in hit]
    miss = query_engines("gitcode:other/repo", "repo", agent_type="coding", username="alice")
    assert rid not in [e["runtime_id"] for e in miss]

    m = {"credential_id": cid, "scope": "repo", "owner_id": "Acme/Repo"}
    assert _member_scope(m, "acme/repo") == "repo"
    assert _member_scope(m, "other/repo") == "global"


def test_non_ascii_case_kept_as_is_on_both_sides():
    cid = _mk_cred("uni", owner_id="Äcme/Repo", repo_key="gitcode:Äcme/Repo")
    rid = _mk_engine("uni", cid)
    same = _mk_task("uni-same", "gitcode:Äcme/Repo", 724611)
    _mk_task("uni-diff", "gitcode:äcme/Repo", 724612)

    with db_lock:
        c = db.cursor()
        sql, params = _claim_candidate_sql(
            "coding", "repo", "", "alice", c, "", "", 10,
            repos=("gitcode:Äcme/Repo",))
        claimed = {r[0] for r in (c.execute(sql, tuple(params)).fetchall() or [])}
        assert claimed == {same}
        assert _engine_scope_ok(c, rid, repo_key="gitcode:Äcme/Repo") is True
        assert _engine_scope_ok(c, rid, repo_key="gitcode:äcme/Repo") is False


def test_claim_query_hits_lower_repo_index():
    from src.domains.runtime.migrations.agent_tasks_repo_lower_index import (
        TABLE,
        ensure_agent_tasks_repo_lower_index,
        INDEX_NAME,
        _index_present,
    )
    with db_lock:
        _had_index = _index_present(db.cursor(), TABLE, INDEX_NAME)
    ensure_agent_tasks_repo_lower_index()
    try:
        with db_lock:
            c = db.cursor()
            sql, params = _claim_candidate_sql(
                "coding", "repo", "acme/repo", "alice", c, "", "", 10,
                repos=("gitcode:acme/repo",))
            plan = [r[3] for r in
                    (c.execute("EXPLAIN QUERY PLAN " + sql, tuple(params)).fetchall() or [])]
        assert not any(p.startswith("SCAN") and "agent_tasks" in p for p in plan), plan
        assert any(INDEX_NAME in p for p in plan), plan
    finally:
        if not _had_index:
            with db_lock:
                c = db.cursor()
                c.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
                db.commit()


def test_index_present_uses_physical_table_in_schema_mode(monkeypatch):
    import sqlite3

    from src.domains.runtime.migrations import agent_tasks_repo_lower_index as mig
    import src.kernel.db as kdb

    monkeypatch.setattr("src.api.db_setup._mysql_backend", lambda: False)
    monkeypatch.setattr(kdb, "get_db_backend", lambda: "sqlite")

    def _db_with_index(table: str):
        conn = sqlite3.connect(":memory:")
        conn.execute(f"CREATE TABLE {table} (runtime_id INT, repo_key TEXT, status TEXT)")
        conn.execute(f"CREATE INDEX {mig.INDEX_NAME} "
                     f"ON {table}(runtime_id, LOWER(repo_key), status)")
        return conn

    monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
    assert mig._index_present(
        _db_with_index("rt_agent_tasks").cursor(), mig.TABLE, mig.INDEX_NAME) is True

    monkeypatch.delenv("GRAPE_SCHEMA_MODE", raising=False)
    assert mig._index_present(
        _db_with_index("agent_tasks").cursor(), mig.TABLE, mig.INDEX_NAME) is True


def test_repo_set_cache_read_once_per_credential(tmp_path, monkeypatch):
    import os, sys
    ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
    sys.path.insert(0, ROOT)
    from src.domains.runtime.engine import service as svc
    from src.kernel.session_manager import db, db_lock

    calls = {"n": 0}
    _orig = svc._credential_repo_keys_locked

    def _counting(c, cred_id):
        calls["n"] += 1
        return _orig(c, cred_id)

    monkeypatch.setattr(svc, "_credential_repo_keys_locked", _counting)
    cid = _mk_cred("cache-probe", owner_id="Acme/Cache", repo_key="gitcode:acme/cache")
    rid = _mk_engine("cache-probe", cid)
    cache = {}
    with db_lock:
        c = db.cursor()
        assert svc._engine_scope_ok(c, rid, repo_key="gitcode:acme/cache",
                                    repo_set_cache=cache) is True
        assert svc._engine_scope_ok(c, rid, repo_key="gitcode:acme/cache",
                                    repo_set_cache=cache) is True
        assert svc._engine_scope_ok(c, rid, repo_key="gitcode:acme/cache") is True
    assert calls["n"] == 2, f"期望缓存命中后共直查 2 次(首读+无缓存路径), 实际 {calls['n']}"

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:acme/cache%'")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_repo_set_cache_set_contract_no_fail_open(tmp_path, monkeypatch):
    import os, sys
    ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
    sys.path.insert(0, ROOT)
    from src.domains.runtime.engine import service as svc
    from src.kernel.session_manager import db, db_lock

    cid = _mk_cred("set-probe", owner_id="Acme/Set", repo_key="gitcode:acme/set")
    rid = _mk_engine("set-probe", cid)
    try:
        cache = {cid: {"acme/set", "acme/owner-fold"}}
        with db_lock:
            c = db.cursor()
            assert svc._engine_scope_ok(c, rid, repo_key="gitcode:acme/set",
                                        repo_set_cache=cache) is True
            assert svc._engine_scope_ok(c, rid, repo_key="gitcode:other/repo",
                                        repo_set_cache=cache) is False
        with db_lock:
            c = db.cursor()
            cache2 = {}
            assert svc._engine_scope_ok(c, rid, repo_key="gitcode:acme/set",
                                       repo_set_cache=cache2) is True
            assert cid in cache2 and "acme/set" in cache2[cid]
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()
