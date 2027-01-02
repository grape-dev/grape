import datetime as _dt
import sqlite3
import threading

import pytest


@pytest.fixture()
def scope_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
        scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '', owner_name TEXT DEFAULT '',
        status TEXT DEFAULT 'offline', healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1,
        last_seen_at TEXT, scene_tags TEXT DEFAULT '["default"]', role_tags TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL, org_id INTEGER DEFAULT 0
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    """)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    import src.domains.runtime.engine.repo_dispatch_policy as rdp
    rdp.clear_privacy_cache()
    monkeypatch.setattr(rdp, "_probe_repo_privacy", lambda rk: False)
    yield c
    rdp.clear_privacy_cache()
    c.close()


def _mk_engine(c, rid, name="opencode", cred=7, scope="repo", owner="o/r",
               status="online", cred_scope=None, cred_owner=None):
    seen = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute("INSERT INTO runtime_credentials (id, scope, owner_id, status) "
              "VALUES (?,?,?,'active')",
              (cred, cred_scope or scope, cred_owner if cred_owner is not None else owner))
    c.execute("INSERT INTO agent_runtimes (id, name, credential_id, scope, owner_id, status, "
              "healthy, installed, last_seen_at) VALUES (?,?,?,?,?,?,1,1,?)",
              (rid, name, cred, scope, owner, status, seen))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
              (rid, "all"))
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    st = c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
    sync_derived_agent_tags(c.cursor(), rid, name, scope, st)
    c.commit()


def _ids(matched):
    return [m["runtime_id"] for m in matched]


def _reason(dropped, rid):
    return next((d["reason"] for d in dropped if d["runtime_id"] == rid), "")


SEL = {"tags": ["engine:opencode"]}
REPO = "gitcode:And-ZJ2/snake-game8081"


def test_foreign_user_engine_not_counted(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="3")
    matched, dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == []
    assert _reason(dropped, 1) == "scope"


def test_user_engine_not_counted_in_selector_broadcast(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="57")
    matched, dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == []
    assert [d.get("reason") for d in dropped] == ["scope"]


def test_other_repo_engine_not_counted(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=21, scope="repo",
               owner="gitcode:And-ZJ2/hello-calculator")
    matched, dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == []
    assert _reason(dropped, 1) == "scope"


def test_same_repo_engine_counted_with_or_without_platform_prefix(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=21, scope="repo",
               owner="And-ZJ2/snake-game8081")
    _mk_engine(scope_db, 2, name="opencode", cred=22, scope="repo", owner=REPO)
    matched, _dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == [1, 2]


def test_local_and_global_engines_counted(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=0, scope="global", owner="")
    _mk_engine(scope_db, 2, name="opencode", cred=31, scope="global", owner="And-ZJ2")
    matched, _dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == [1, 2]


def test_missing_context_still_excludes_user_engines(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="3")
    _mk_engine(scope_db, 2, name="opencode", cred=21, scope="repo", owner="gitcode:o/other")
    matched, dropped = selector_candidate_engines(SEL, "issue")
    assert _ids(matched) == [2]
    assert [d.get("reason") for d in dropped if d.get("runtime_id") == 1] == ["scope"]


def test_enqueue_gate_rejects_when_only_foreign_engines_match(scope_db):
    from src.domains.runtime.engine.engine_select import selector_enqueue_failure_reason
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="3")
    _mk_engine(scope_db, 2, name="opencode", cred=21, scope="repo",
               owner="gitcode:And-ZJ2/hello-calculator")
    reason = selector_enqueue_failure_reason(SEL, "issue", repo_key=REPO, user_id=57)
    assert reason, "外档引擎不应被算作可承接命中"


def test_user_owner_non_numeric_blocked(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="songspace")
    matched, dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == []
    assert _reason(dropped, 1) == "scope"


def test_repo_owner_with_prefix_matches_claim_candidate_set(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=21, scope="repo",
               owner="gitcode:o/r")
    matched, _dropped = selector_candidate_engines(SEL, "issue", repo_key="gitcode:o/r",
                                                   user_id=57)
    assert _ids(matched) == [1]
    matched2, _dropped2 = selector_candidate_engines(SEL, "issue", repo_key="github:o/r",
                                                     user_id=57)
    assert _ids(matched2) == [1]
    matched3, dropped3 = selector_candidate_engines(SEL, "issue", repo_key="github:o/other",
                                                    user_id=57)
    assert _ids(matched3) == []
    assert _reason(dropped3, 1) == "scope"


def test_credential_scope_wins_over_mirror_columns(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=21, scope="global", owner="",
               cred_scope="repo", cred_owner="gitcode:And-ZJ2/hello-calculator")
    matched, dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == []
    assert _reason(dropped, 1) == "scope"


def test_missing_credential_table_falls_back_to_mirror_columns(scope_db):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _mk_engine(scope_db, 1, name="opencode", cred=21, scope="repo", owner=REPO)
    scope_db.execute("DROP TABLE runtime_credentials")
    matched, _dropped = selector_candidate_engines(SEL, "issue", repo_key=REPO, user_id=57)
    assert _ids(matched) == [1]


def test_pr_subscription_enqueue_paths_thread_user_id():
    import ast
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains", "runtime",
                        "pipeline", "event_pipeline.py")
    src = open(os.path.abspath(path), encoding="utf-8").read()
    tree = ast.parse(src)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    for name in ("_dispatch_pr_subscription_extra", "_dispatch_pr_subscription_redispatch"):
        fn = funcs.get(name)
        assert fn is not None, f"{name} 不存在（函数改名需同步本守护）"
        seg = ast.get_source_segment(src, fn) or ""
        assert '_scene_pool_gate(scene_id, "qa", repo_key=repo_key, user_id=_sub_uid)' in seg, \
            f"{name}: _scene_pool_gate 未传 user_id"
        tail = seg.split("_enqueue_pipeline_task", 1)
        assert len(tail) == 2 and "user_id=_sub_uid" in tail[1][:400], \
            f"{name}: _enqueue_pipeline_task 未传 user_id（任务行与 gate 不同尺）"


def test_preview_endpoint_marks_foreign_engines_scope(scope_db):
    from src.domains.mgmt.routes.scenes import EngineSelectorPreviewBody, engine_selector_preview
    _mk_engine(scope_db, 1, name="opencode", cred=11, scope="user", owner="3")
    _mk_engine(scope_db, 2, name="opencode", cred=21, scope="repo",
               owner="gitcode:And-ZJ2/hello-calculator")
    _mk_engine(scope_db, 3, name="opencode", cred=31, scope="global", owner="And-ZJ2")
    out = engine_selector_preview(
        EngineSelectorPreviewBody(tags=SEL["tags"], agent_type="issue",
                                  repo="And-ZJ2/snake-game8081"),
        user={"id": 57})
    assert out["matched"] == [3]
    assert out["engines"]["1"] == {"hit": False, "reason": "scope"}
    assert out["engines"]["2"] == {"hit": False, "reason": "scope"}
    assert out["engines"]["3"] == {"hit": True, "reason": ""}
