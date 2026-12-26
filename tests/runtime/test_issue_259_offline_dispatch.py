import datetime
import json
import time

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es
from src.domains.runtime.engine import service as svc


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "unified_user_mapping",
                  "user_repos", "engine_capabilities", "task_messages"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "unified_user_mapping",
                  "user_repos", "engine_capabilities", "task_messages"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
            except Exception:
                pass
        db.commit()


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_cred(name, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            ("h" + name, name, "dev-" + name, scope, owner_id, "tester"))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, *, credential_id, status="online", healthy=1, installed=1,
               scope="global", owner_id="", last_seen=None) -> int:
    ls = last_seen if last_seen is not None else _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, installed, ls, scope, owner_id))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)",
            (rid,))
        db.commit()
        return rid


def _mk_scene(scene_id, agent_type, engine_ids, user_id=1, repo_key=""):
    with db_lock:
        c = db.cursor()
        try:
            c.execute("INSERT OR IGNORE INTO user_repos (user_id, repo_key, owner, name, is_join) VALUES (?, 'gitcode:owner/repo', 'owner', 'repo', 1)", (user_id,))
        except Exception:
            pass
        db.commit()
    nodes = [{"id": agent_type, "tag": agent_type, "skill": "test-skill",
              "mode": "emit", "next": "done", "handoff": "complete",
              "engine_runtime_ids": engine_ids}]
    from src.domains.mgmt.pipeline_config import create_custom_scene
    _rk = repo_key or "owner/repo"
    _rk = _rk.split(":")[-1] if ":" in _rk else _rk
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=_rk, nodes=nodes)


def _stale_ts(seconds_ago):
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(seconds=seconds_ago)).isoformat()


class TestScenePoolHealthFilter:

    def test_offline_engine_filtered_out(self):
        ok_eng = _mk_engine("opencode-ok", credential_id=_mk_cred("c-ok"))
        dead_eng = _mk_engine("opencode-dead", credential_id=_mk_cred("c-dead"), status="offline")
        _mk_scene("sc259-a", "vod", [ok_eng, dead_eng])
        result = es.get_scene_pool_engine_ids("sc259-a", "vod", repo_key="owner/repo", user_id=1)
        assert result is not None and json.loads(result) == [ok_eng]

    def test_stale_heartbeat_filtered_out(self):
        ok_eng = _mk_engine("opencode-ok2", credential_id=_mk_cred("c-ok2"))
        stale_eng = _mk_engine("opencode-stale", credential_id=_mk_cred("c-stale"),
                               status="online", last_seen=_stale_ts(400))
        _mk_scene("sc259-b", "vod", [ok_eng, stale_eng])
        result = es.get_scene_pool_engine_ids("sc259-b", "vod", repo_key="owner/repo", user_id=1)
        assert result is not None and json.loads(result) == [ok_eng]

    def test_all_offline_returns_none(self):
        dead1 = _mk_engine("opencode-d1", credential_id=_mk_cred("c-d1"), status="offline")
        dead2 = _mk_engine("opencode-d2", credential_id=_mk_cred("c-d2"),
                           status="online", last_seen=_stale_ts(999))
        _mk_scene("sc259-c", "vod", [dead1, dead2])
        result = es.get_scene_pool_engine_ids("sc259-c", "vod", repo_key="owner/repo", user_id=1)
        assert result is None

    def test_no_config_returns_empty_string(self):
        _mk_scene("sc259-d", "vod", [])
        result = es.get_scene_pool_engine_ids("sc259-d", "vod", repo_key="owner/repo", user_id=1)
        assert result == ""

    def test_fresh_heartbeat_kept(self):
        fresh = _mk_engine("opencode-fresh", credential_id=_mk_cred("c-fresh"),
                           last_seen=_stale_ts(90))
        _mk_scene("sc259-e", "vod", [fresh])
        result = es.get_scene_pool_engine_ids("sc259-e", "vod", repo_key="owner/repo", user_id=1)
        assert result is not None and json.loads(result) == [fresh]


class TestCheckPoolEnginesReachable:

    def test_stale_heartbeat_not_reachable(self):
        eng = _mk_engine("opencode-r1", credential_id=_mk_cred("c-r1"),
                         status="online", last_seen=_stale_ts(400))
        assert svc._check_pool_engines_reachable([eng], "vod", "owner/repo") is False

    def test_null_heartbeat_not_reachable(self):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET last_seen_at=NULL WHERE id=?", (eng_id := _mk_engine("opencode-r2", credential_id=_mk_cred("c-r2")),))
            db.commit()
        assert svc._check_pool_engines_reachable([eng_id], "vod", "owner/repo") is False

    def test_fresh_reachable(self):
        eng = _mk_engine("opencode-r3", credential_id=_mk_cred("c-r3"))
        assert svc._check_pool_engines_reachable([eng], "vod", "owner/repo") is True


class TestReapStaleRuntimes:

    def _mk_task(self, runtime_id, status, started_at=None, created=None):
        import uuid as _uuid
        tid = f"t-{runtime_id}-{status}-{_uuid.uuid4().hex[:6]}"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, prompt, repo_key, agent_type, skill, status, runtime_id, "
                "started_at, created_at, event_seq) "
                "VALUES (?, 'sess-259', 'p', 'owner/repo', 'vod', 's', ?, ?, ?, ?, 0)",
                (tid, status, runtime_id,
                 started_at or _now(), created or _now()))
            db.commit()
            return tid

    def test_null_last_seen_reaped(self):
        with db_lock:
            c = db.cursor()
            cid = _mk_cred("c-null")
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, last_seen_at, scope, owner_id) "
                "VALUES ('ghost', 'ghost', ?, 'online', 1, 1, NULL, 'global', '')", (cid,))
            rid = c.lastrowid
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)", (rid,))
            db.commit()
        svc.reap_stale_runtimes()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM agent_runtimes WHERE id=?", (rid,))
            assert c.fetchone()[0] == "offline"

    def test_dispatched_recovered_fast_running_not(self):
        eng = _mk_engine("opencode-rc", credential_id=_mk_cred("c-rc"),
                         status="online", last_seen=_stale_ts(400))
        t_disp = self._mk_task(eng, "dispatched")
        t_run_fresh = self._mk_task(eng, "running", started_at=_now())
        t_run_old = self._mk_task(eng, "running",
                                  started_at=(datetime.datetime.now(datetime.timezone.utc)
                                              - datetime.timedelta(seconds=3700)).isoformat())
        svc.reap_stale_runtimes()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (t_disp,))
            assert c.fetchone()[0] == "queued"
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (t_run_fresh,))
            assert c.fetchone()[0] == "running"
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (t_run_old,))
            assert c.fetchone()[0] == "queued"
            c.execute("SELECT status FROM agent_runtimes WHERE id=?", (eng,))
            assert c.fetchone()[0] == "offline"

    def test_recovered_count_multi_running(self):
        eng = _mk_engine("opencode-rc2", credential_id=_mk_cred("c-rc2"),
                         status="online", last_seen=_stale_ts(400))
        old_ts = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(seconds=3700)).isoformat()
        older_ts = (datetime.datetime.now(datetime.timezone.utc)
                    - datetime.timedelta(seconds=3800)).isoformat()
        t_old1 = self._mk_task(eng, "running", started_at=old_ts)
        t_old2 = self._mk_task(eng, "running", started_at=older_ts)
        t_fresh = self._mk_task(eng, "running", started_at=_now())
        result = svc.reap_stale_runtimes()
        entry = next(r for r in result["reaped"] if r["runtime_id"] == eng)
        assert entry["recovered_tasks"] == 2
        with db_lock:
            c = db.cursor()
            for tid in (t_old1, t_old2):
                c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
                assert c.fetchone()[0] == "queued"
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (t_fresh,))
            assert c.fetchone()[0] == "running"

    def test_recovered_count_zero_when_no_tasks(self):
        eng = _mk_engine("opencode-rc3", credential_id=_mk_cred("c-rc3"),
                         status="online", last_seen=_stale_ts(400))
        self._mk_task(eng, "running", started_at=_now())
        result = svc.reap_stale_runtimes()
        entry = next(r for r in result["reaped"] if r["runtime_id"] == eng)
        assert entry["recovered_tasks"] == 0


class TestDirectDispatchStaleCheck:

    def test_stale_direct_dropped_to_pool(self):
        from src.api.pipeline_executor import _enqueue_via_pipeline
        stale_eng = _mk_engine("opencode-dd", credential_id=_mk_cred("c-dd"),
                               status="online", last_seen=_stale_ts(400))
        evt = {"repo_key": "owner/repo", "issue_id": "#1", "payload": {}, "actor": "",
               "repository": "owner/repo", "source": "gitcode"}
        import os
        os.environ["GRAPE_PIPELINE_MODE"] = "legacy"
        result = _enqueue_via_pipeline("owner/repo", 1, "vod", "test-skill", evt,
                                        stale_eng, "#1", "vod")
        assert result.get("error") == "no engine available"

    def test_fresh_direct_kept(self):
        from src.api.pipeline_executor import _enqueue_via_pipeline
        fresh_eng = _mk_engine("opencode-df", credential_id=_mk_cred("c-df"))
        evt = {"repo_key": "owner/repo", "issue_id": "#2", "payload": {}, "actor": "",
               "repository": "owner/repo", "source": "gitcode"}
        import os
        os.environ["GRAPE_PIPELINE_MODE"] = "legacy"
        result = _enqueue_via_pipeline("owner/repo", 2, "vod", "vod", evt,
                                        fresh_eng, "#2", "vod")
        assert not result.get("error"), result
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, status FROM agent_tasks WHERE event_seq=2 ORDER BY created_at DESC")
            row = c.fetchone()
            assert row is not None, "task row not found"
            assert row[0] == fresh_eng
