import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import overview as ov



def _reset(uid=4242):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM user_repos WHERE user_id=?",
            "DELETE FROM agent_tasks WHERE id LIKE 't_obsov_%'",
            "DELETE FROM obs_llm_usage WHERE task_id LIKE 't_obsov_%'",
        ):
            try:
                c.execute(sql, (uid,)) if "user_id" in sql else c.execute(sql)
            except Exception:
                pass
        db.commit()


def _grant_repo(uid, repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (uid, repo_key, owner, name))
        db.commit()


def _make_task(uid, tid, repo_key, status, created, completed, started=None):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, agent_type,"
            " user_id, status, created_at, started_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "s-" + tid, 1, "p", repo_key, "coding", uid, status,
             created, started, completed))
        db.commit()


def _make_usage(tid, repo_key, model, i, o, cr=0, cw=0, rz=0, created=None):
    from src.kernel.session_manager import db, db_lock
    created = created or _iso(datetime.now(timezone.utc))
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, repo_key, model_key,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"{tid}:1", tid, 1, 0, "hermes", repo_key, model, i, o, cr, cw, rz, created, created))
        db.commit()


def _iso(dt):
    return dt.isoformat()



def test_out_of_scope_repo_is_404():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0}
    with pytest.raises(ov.RepoNotVisible):
        ov.build_overview(user, repo="org/someone-elses-repo", range_str="24h")
    got = ov.build_overview(user, repo="org/mine", range_str="24h")
    assert got["scope"]["repos"] == 1


def test_empty_scope_returns_empty_not_everything():
    user = {"id": 987654, "username": "nobody", "org_id": 0}
    got = ov.build_overview(user, repo="", range_str="24h")
    assert got["scope"]["repos"] == 0
    assert got["kpis"]["queue_depth"] == 0
    assert got["charts"]["model_share"] == []
    assert sum(got["charts"]["task_outcome"]["completed"]) == 0


def test_other_users_tasks_are_not_visible():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0}
    now = datetime.now(timezone.utc)
    _make_task(uid, "t_obsov_mine", "gitcode:org/mine", "completed",
               _iso(now - timedelta(minutes=10)), _iso(now - timedelta(minutes=9)),
               _iso(now - timedelta(minutes=9, seconds=30)))
    _make_task(uid, "t_obsov_theirs", "gitcode:org/theirs", "failed",
               _iso(now - timedelta(minutes=10)), _iso(now - timedelta(minutes=5)),
               _iso(now - timedelta(minutes=9)))
    _make_usage("t_obsov_mine", "gitcode:org/mine", "glm-5.3", 1000, 100,)
    _make_usage("t_obsov_theirs", "gitcode:org/theirs", "glm-5.3", 999999, 999999)

    got = ov.build_overview(user, repo="", range_str="24h")
    to = got["charts"]["task_outcome"]
    assert sum(to["completed"]) == 1, "应只看到自己仓库的 1 个完成任务"
    assert sum(to["failed"]) == 0, "他人仓库的失败任务不得出现"
    assert got["kpis"]["tokens"] == 1100, f"用量应只含自己仓库: {got['kpis']['tokens']}"
    _reset(uid)



def test_kpis_and_charts_are_computed():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0}
    now = datetime.now(timezone.utc)
    for i, (st, dur) in enumerate([("completed", 10), ("completed", 20), ("failed", 30)]):
        _make_task(uid, f"t_obsov_{i}", "gitcode:org/mine", st,
                   _iso(now - timedelta(hours=2)), _iso(now - timedelta(minutes=5 * i + 1)),
                   _iso(now - timedelta(minutes=5 * i + 1 + dur)))
    _make_task(uid, "t_obsov_q", "gitcode:org/mine", "queued", _iso(now), None, None)
    _make_usage("t_obsov_0", "gitcode:org/mine", "glm-5.3", 1000, 100, cr=500, rz=20)
    _make_usage("t_obsov_1", "gitcode:org/mine", "deepseek-v4-flash-0731", 300, 30)

    got = ov.build_overview(user, repo="", range_str="24h")
    k = got["kpis"]
    assert k["queue_depth"] == 1, k
    assert k["success_rate"] == pytest.approx(66.7, abs=0.1), k
    assert k["p95_duration_s"] is not None and k["p95_duration_s"] >= 10
    assert k["tokens"] == 1950, k
    ms = got["charts"]["model_share"]
    assert [m["model"] for m in ms] == ["glm-5.3", "deepseek-v4-flash-0731"], ms
    assert ms[0]["tokens"] == 1620
    assert round(sum(m["share"] for m in ms), 1) == 100.0
    tt = got["charts"]["token_trend"]
    assert sum(tt["input"]) == 1300 and sum(tt["cache"]) == 500
    _reset(uid)


def test_response_has_no_platform_infrastructure_fields():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    got = ov.build_overview({"id": uid, "username": "u4242", "org_id": 0}, range_str="24h")
    blob = json.dumps(got, ensure_ascii=False).lower()
    for banned in ("threads_connected", "aborted_connects", "max_used_connections",
                   "pool", "mysql", "pool_size", "database"):
        assert banned not in blob, f"响应里出现了平台内部信息: {banned}"
    _reset(uid)



def test_tokens_and_model_share_follow_range_window():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0}
    now = datetime.now(timezone.utc)
    _make_usage("t_obsov_recent", "gitcode:org/mine", "glm-5.3", 100, 10,
                created=_iso(now - timedelta(minutes=30)))
    _make_usage("t_obsov_old", "gitcode:org/mine", "deepseek-v4-flash-0731", 9000, 999,
                created=_iso(now - timedelta(days=3)))

    got_1h = ov.build_overview(user, repo="", range_str="1h")
    got_24h = ov.build_overview(user, repo="", range_str="24h")
    got_7d = ov.build_overview(user, repo="", range_str="7d")

    assert got_1h["kpis"]["tokens"] == 110, got_1h["kpis"]
    assert got_24h["kpis"]["tokens"] == 110, got_24h["kpis"]
    assert got_7d["kpis"]["tokens"] == 10109, got_7d["kpis"]

    ms_24h = got_24h["charts"]["model_share"]
    assert [m["model"] for m in ms_24h] == ["glm-5.3"], ms_24h
    assert ms_24h[0]["share"] == 100.0, ms_24h
    ms_7d = got_7d["charts"]["model_share"]
    assert {m["model"] for m in ms_7d} == {"glm-5.3", "deepseek-v4-flash-0731"}, ms_7d
    assert round(sum(m["share"] for m in ms_7d), 1) == 100.0, ms_7d
    _reset(uid)


def test_model_share_normalizes_rows_without_effective_model():
    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    _make_usage("t_obsov_known", "gitcode:org/mine", "glm-5.3", 100, 10)
    _make_usage("t_obsov_blank", "gitcode:org/mine", "", 400, 40)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, repo_key,"
            " model_key, model_raw, input_tokens, output_tokens, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("t_obsov_raw:1", "t_obsov_raw", 1, 0, "hermes", "gitcode:org/mine",
             "", "deepseek-v4", 200, 20,
             _iso(datetime.now(timezone.utc)), _iso(datetime.now(timezone.utc))))
        db.commit()

    got = ov.build_overview({"id": uid, "username": "u4242", "org_id": 0}, range_str="24h")
    assert got["kpis"]["tokens"] == 770, got["kpis"]
    ms = got["charts"]["model_share"]
    assert {m["model"]: m["tokens"] for m in ms} == {
        "unknown": 440, "deepseek-v4": 220, "glm-5.3": 110}, ms
    assert round(sum(m["share"] for m in ms), 1) == 100.0
    tt = got["charts"]["token_trend"]
    assert sum(tt["input"]) == 700 and sum(tt["output"]) == 70
    _reset(uid)



def test_route_maps_out_of_scope_to_404_and_returns_json():
    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app

    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0, "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    app.dependency_overrides[require_admin] = lambda: user
    try:
        with TestClient(app) as cli:
            r = cli.get("/api/obs/overview", params={"repo": "org/others", "range": "24h"})
            assert r.status_code == 404, r.text
            r = cli.get("/api/obs/overview", params={"range": "24h"})
            assert r.status_code == 200, r.text
            body = r.json()
            assert set(body) >= {"range", "bucket_seconds", "kpis", "charts", "scope"}
            assert body["range"] == "24h"
            r = cli.get("/api/obs/overview", params={"range": "99y"})
            assert r.status_code == 200 and r.json()["range"] == ov.DEFAULT_RANGE
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)
        _reset(uid)

def test_issue_6742_build_overview_stale_reason(monkeypatch):
    import src.domains.insight.observability.metric_rollup as mr
    from src.kernel.gsb import metrics as gm

    uid = 4242
    _reset(uid)
    _grant_repo(uid, "gitcode:org/mine")
    user = {"id": uid, "username": "u4242", "org_id": 0}
    monkeypatch.setattr(mr, "overview_trends", lambda *a, **k: None)

    monkeypatch.setattr(gm, "write_ambiguous_snapshot",
                        lambda window_seconds=None: {"total": 3, "instances": 2,
                                                     "by_instance": {"a": 2, "b": 1}})
    got = ov.build_overview(user, range_str="24h")
    assert got["charts"]["source"] == "live"
    assert got["charts"]["stale_reason"] == "event_write_failure"

    monkeypatch.setattr(gm, "write_ambiguous_snapshot",
                        lambda window_seconds=None: {"total": 0, "instances": 0,
                                                     "by_instance": {}})
    got = ov.build_overview(user, range_str="24h")
    assert got["charts"]["stale_reason"] == "rollup_lag"
    _reset(uid)


def test_issue_6742_empty_scope_is_not_stale(monkeypatch):
    import src.domains.insight.observability.metric_rollup as mr

    monkeypatch.setattr(mr, "overview_trends", lambda *a, **k: None)
    user = {"id": 987654, "username": "nobody", "org_id": 0}
    got = ov.build_overview(user, range_str="24h")
    assert got["scope"]["repos"] == 0
    assert "stale_reason" not in got["charts"]
