import pytest
import sys
sys.path.insert(0, '/opt/grape')

from src.domains.runtime.engine import service


@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    import sqlite3
    db_path = str(tmp_path / "test.db")
    test_db = sqlite3.connect(db_path, check_same_thread=False)
    test_db.row_factory = sqlite3.Row

    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY,
        agent_session_id TEXT DEFAULT '',
        runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER,
        issue_id TEXT,
        repo_key TEXT DEFAULT '',
        agent_type TEXT,
        skill TEXT,
        prompt TEXT DEFAULT '',
        cwd TEXT DEFAULT '',
        status TEXT DEFAULT 'queued',
        created_at TEXT,
        started_at TEXT,
        completed_at TEXT,
        attempts INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '',
        pool_agent_type TEXT DEFAULT '',
        pool_engine_ids TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        user_id INTEGER DEFAULT 0,
        skill_id INTEGER,
        exit_code INTEGER,
        result_text TEXT DEFAULT '',
        errors TEXT DEFAULT '',
        stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}',
        project_info_files TEXT DEFAULT '{}',
        project_info_meta TEXT DEFAULT '{}',
        project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}',
        env_extra TEXT DEFAULT '{}',
        agent_type_col TEXT DEFAULT '',
        server_url TEXT DEFAULT '',
        account TEXT DEFAULT '',
        repo_gitcode_token TEXT DEFAULT '',
        runtime_session_id TEXT DEFAULT '',
        affinity_runtime_id INTEGER DEFAULT 0,
        event_type TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY,
        credential_id INTEGER DEFAULT 0,
        name TEXT,
        status TEXT DEFAULT 'online',
        healthy INTEGER DEFAULT 1,
        probe_status TEXT DEFAULT '',
        busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4,
        agent_tags TEXT DEFAULT '[]',
        scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '',
        host_name TEXT DEFAULT '',
        last_seen_at TEXT
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY,
        scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '',
        device_name TEXT,
        last_ip TEXT,
        status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER,
        tag TEXT,
        max_concurrent INTEGER DEFAULT 4,
        enabled INTEGER DEFAULT 1
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY,
        event_type TEXT,
        repo_key TEXT,
        status TEXT,
        created_at TEXT,
        runtime TEXT,
        payload TEXT DEFAULT ''
    );
    """)

    monkeypatch.setattr(service, 'db', test_db)
    monkeypatch.setattr(service, 'db_lock', __import__('threading').Lock())

    import src.kernel.session_manager as _sm
    import src.domains.runtime.engine.health_scorer as _hs
    monkeypatch.setattr(_sm, 'db', test_db)
    monkeypatch.setattr(_sm, 'db_lock', __import__('threading').Lock())
    _hs._cache.clear()

    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    test_db.execute("INSERT INTO agent_runtimes (id, name, status, agent_tags, credential_id, last_seen_at) VALUES (76, 'codearts', 'online', '[\"vod\"]', 63, ?)", (_now,))
    test_db.execute("INSERT INTO runtime_credentials (id, scope, owner_name) VALUES (63, 'global', '')")
    test_db.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (76, 'vod', 4, 1)")
    test_db.execute("INSERT INTO agent_runtimes (id, name, status, agent_tags, credential_id, last_seen_at) VALUES (999, 'other-eng', 'online', '[\"vod\"]', 63, ?)", (_now,))
    test_db.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (999, 'vod', 4, 1)")

    test_db.execute("""
        INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, agent_session_id, issue_session_id, created_at, agent_type)
        VALUES ('t_skip_me', 'queued', 0, 'vod', '[999]', 's1', 'is1', '2026-08-31T06:55:00', 'vod')
    """)
    test_db.execute("""
        INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, agent_session_id, issue_session_id, created_at, agent_type)
        VALUES ('t_4e73a9363f87', 'queued', 0, 'vod', '[76]', 's2', 'is2', '2026-08-31T06:55:46', 'vod')
    """)
    test_db.commit()
    yield
    test_db.close()


def test_claim_by_tag_global_scope_skip_loop_passes_params(setup_db):
    result = service.claim_by_tag('vod', 76)
    
    assert result is not None, "claim_by_tag returned None — SQL params bug not fixed!"
    assert result['id'] == 't_4e73a9363f87', f"expected t_4e73a9363f87, got {result.get('id')}"
    assert result['status'] == 'running'


def test_claim_by_tag_all_tag_still_works(setup_db):
    from src.domains.runtime.engine import service as svc
    svc.db.execute("""
        INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, agent_session_id, issue_session_id, created_at, agent_type)
        VALUES ('t_all_test', 'queued', 0, 'qa', '', 's3', 'is3', '2026-08-31T07:00:00', 'qa')
    """)
    svc.db.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (76, 'all', 4, 1)")
    svc.db.commit()
    
    result = service.claim_by_tag('all', 76)
    assert result is not None, "claim_by_tag 'all' returned None unexpectedly"


def test_claim_by_tag_repo_scope_prefix_mismatch(setup_db):
    from src.domains.runtime.engine import service as svc
    svc.db.execute("INSERT INTO agent_runtimes (id, name, status, credential_id, last_seen_at) VALUES (173, 'opencode', 'online', 167, ?)", (
        __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(),))
    svc.db.execute("INSERT INTO runtime_credentials (id, scope, owner_id, owner_name) VALUES (167, 'repo', 'Sinkear/AgentLens', 'Sinkear')")
    svc.db.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (173, 'all', 4, 1)")
    svc.db.execute("""
        INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, agent_session_id, issue_session_id, created_at, agent_type, repo_key)
        VALUES ('t_repo_prefix', 'queued', 0, 'vod', '[173]', 's4', 'is4', '2026-08-31T08:00:00', 'vod', 'gitcode:Sinkear/AgentLens')
    """)
    svc.db.commit()

    result = service.claim_by_tag('all', 173)
    assert result is not None, "claim_by_tag repo scope returned None — owner_id/repo_key prefix mismatch not fixed!"
    assert result['id'] == 't_repo_prefix', f"expected t_repo_prefix, got {result.get('id')}"
