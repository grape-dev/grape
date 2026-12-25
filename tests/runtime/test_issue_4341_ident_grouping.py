import os
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

OWNER, REPO = "acme", "hello4341"
BARE_RK = f"{OWNER}/{REPO}"
GITEE_RK = f"gitee:{BARE_RK}"
GITCODE_RK = f"gitcode:{BARE_RK}"

BASE_SEQ = 4341000



def _cleanup():
    with db_lock:
        c = db.cursor()
        for table in ("events", "issue", "issue_state", "agent_tasks", "managed_repos"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key IN (?,?,?)",
                          (BARE_RK, GITEE_RK, GITCODE_RK))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _db():
    from src.api.db_setup import init_database
    init_database()
    _cleanup()
    with db_lock:
        c = db.cursor()
        for _rk in (GITEE_RK, GITCODE_RK):
            c.execute(
                "INSERT OR REPLACE INTO managed_repos "
                "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                (_rk, OWNER, REPO, BARE_RK))
        db.commit()
    yield
    _cleanup()


def _seed_event(seq, repo_key, issue_id, agent="vod", event_type="issue_opened"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, runtime, skill, status, exit_code, duration, "
            "agent_logs, result, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),datetime('now'))",
            (seq, repo_key, event_type, "webhook", issue_id, f"t-{issue_id}", f"s-{issue_id}",
             "", "{}", agent, "opencode", f"{agent}-cli", "completed", 0, 1.0, "[]", "r"))
        db.commit()


def _seed_issue(repo_key, number, stage="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES ('u1','',?,?,?,'active')", (repo_key, number, f"card-{number}"))
        c.execute("UPDATE issue SET stage=?, owner_agent=? WHERE id=?",
                  (stage, stage, c.lastrowid))
        db.commit()


def _seed_issue_state(repo_key, issue_id, stage="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (repo_key, issue_id, stage, stage))
        db.commit()


def _headers(repo_key):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i4341-{uuid.uuid4().hex}", repo_key=repo_key,
        agent_type="coding", user_id="")
    return {"Authorization": f"Bearer {tok}"}


def _mod():
    from src.domains.runtime.routes import issues as _issues
    return _issues



def test_num_from_issue_id_full_ident():
    iss = _mod()
    assert iss._num_from_issue_id("#IKXR3B") == "IKXR3B"
    assert iss._num_from_issue_id("IKXR3B") == "IKXR3B"
    assert iss._num_from_issue_id("#IKXR3A") == "IKXR3A"
    assert iss._num_from_issue_id("#IKXR3C") == "IKXR3C"


def test_num_from_issue_id_numeric_compat():
    iss = _mod()
    assert iss._num_from_issue_id("5") == "5"
    assert iss._num_from_issue_id("#5") == "5"
    assert iss._num_from_issue_id("3") == "3"


def test_num_from_issue_id_pseudo_pr_empty():
    iss = _mod()
    assert iss._num_from_issue_id("#pr_1_scene") == ""
    assert iss._num_from_issue_id("") == ""



def test_group_keys_unique_mixed_idents():
    iss = _mod()
    _seed_event(BASE_SEQ + 1, GITEE_RK, "#IKXR3A")
    _seed_event(BASE_SEQ + 2, GITEE_RK, "#IKXR3B")
    _seed_event(BASE_SEQ + 3, GITEE_RK, "#IKXR3C")
    _seed_event(BASE_SEQ + 4, GITCODE_RK, "#3")
    _seed_event(BASE_SEQ + 5, GITEE_RK, "#pr_7_scene")

    group = iss._group_events_by_issue([GITEE_RK, GITCODE_RK])

    assert set(group.keys()) == {"gitee:IKXR3A", "gitee:IKXR3B", "gitee:IKXR3C", "gitcode:3"}, \
        f"分组键不唯一：{sorted(group.keys())}"
    for key, evs in group.items():
        assert len(evs) == 1, f"{key} 混入其它 issue 的事件：{[e['seq'] for e in evs]}"


def test_group_key_shape_uses_provider_prefix():
    iss = _mod()
    assert iss._issue_group_key(GITEE_RK, "IKXR3B") == "gitee:IKXR3B"
    assert iss._issue_group_key(GITCODE_RK, "3") == "gitcode:3"
    assert iss._issue_group_key(GITEE_RK, "#IKXR3B") == "gitee:IKXR3B"
    assert iss._issue_group_key(BARE_RK, "IKXR3B") == "gitcode:IKXR3B"


def test_group_events_not_merged_across_providers():
    iss = _mod()
    _seed_event(BASE_SEQ + 11, GITCODE_RK, "#3", agent="vod")
    _seed_event(BASE_SEQ + 12, GITEE_RK, "#3", agent="coding")

    group = iss._group_events_by_issue([GITCODE_RK, GITEE_RK])

    assert set(group.keys()) == {"gitcode:3", "gitee:3"}, f"归组层应分桶：{sorted(group)}"
    assert [e["agent_type"] for e in group["gitcode:3"]] == ["vod"]
    assert [e["agent_type"] for e in group["gitee:3"]] == ["coding"]
    merged = iss._issue_group_events(group, [GITCODE_RK, GITEE_RK], "3")
    assert [e["seq"] for e in merged] == [BASE_SEQ + 11, BASE_SEQ + 12]


def test_group_events_lookup_by_ident():
    iss = _mod()
    _seed_event(BASE_SEQ + 21, GITEE_RK, "#IKXR3A")
    _seed_event(BASE_SEQ + 22, GITEE_RK, "#IKXR3C")

    group = iss._group_events_by_issue(iss._repo_keys_of(OWNER, REPO))

    assert [e["seq"] for e in iss._issue_group_events(group, iss._repo_keys_of(OWNER, REPO), "IKXR3A")] \
        == [BASE_SEQ + 21]
    assert [e["seq"] for e in iss._issue_group_events(group, iss._repo_keys_of(OWNER, REPO), "IKXR3C")] \
        == [BASE_SEQ + 22]
    assert iss._issue_group_events(group, iss._repo_keys_of(OWNER, REPO), "IKXR3B") == []



def test_stage_map_issue_state_fallback_full_ident():
    iss = _mod()
    _seed_issue_state(GITEE_RK, "#IKXR3C")

    stage_map = iss._issue_stage_map([GITEE_RK])

    assert "IKXR3C" in stage_map, f"兜底键未对齐完整 ident：{sorted(stage_map)}"
    assert "3" not in stage_map


def test_stage_map_issue_table_and_state_same_key():
    iss = _mod()
    _seed_issue(GITEE_RK, "IKXR3B", stage="coding")
    _seed_issue_state(GITEE_RK, "#IKXR3B", stage="qa")

    stage_map = iss._issue_stage_map([GITEE_RK])

    assert sorted(stage_map) == ["IKXR3B"]
    assert stage_map["IKXR3B"]["stage"] == "coding", "issue 单表为权威，兜底不得覆盖"



def test_events_endpoint_no_cross_issue_leak():
    for num in ("IKXR3A", "IKXR3B", "IKXR3C"):
        _seed_issue(GITEE_RK, num)
    _seed_event(BASE_SEQ + 31, GITEE_RK, "#IKXR3A")
    _seed_event(BASE_SEQ + 32, GITEE_RK, "#IKXR3C")

    r = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3B/events", headers=_headers(GITEE_RK))
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 0, f"串号：{r.json()['events']}"

    r = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3A/events", headers=_headers(GITEE_RK))
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 1
    assert [e["seq"] for e in d["events"]] == [BASE_SEQ + 31]


def test_pipeline_endpoint_segments_non_empty_for_alnum_ident():
    for num in ("IKXR3A", "IKXR3B"):
        _seed_issue(GITEE_RK, num)
    _seed_event(BASE_SEQ + 41, GITEE_RK, "#IKXR3A", agent="vod")
    _seed_event(BASE_SEQ + 42, GITEE_RK, "#IKXR3A", agent="issue", event_type="a2a_event")

    d = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3A/pipeline",
                   headers=_headers(GITEE_RK)).json()
    assert [s["seq"] for s in d["segments"]] == [BASE_SEQ + 41, BASE_SEQ + 42]
    assert [s["agent"] for s in d["segments"]] == ["vod", "issue"]
    assert d["status"] == "completed"


def test_pipeline_endpoint_empty_for_ident_without_events():
    for num in ("IKXR3A", "IKXR3B"):
        _seed_issue(GITEE_RK, num)
    _seed_event(BASE_SEQ + 51, GITEE_RK, "#IKXR3A")

    d = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3B/pipeline",
                   headers=_headers(GITEE_RK)).json()
    assert d["segments"] == []
    assert d["status"] == "unknown"


def test_pipeline_numeric_number_does_not_return_gitee_events():
    _seed_issue(GITCODE_RK, "3")
    for num in ("IKXR3A", "IKXR3C"):
        _seed_issue(GITEE_RK, num)
    _seed_event(BASE_SEQ + 61, GITCODE_RK, "#3", agent="vod")
    _seed_event(BASE_SEQ + 62, GITEE_RK, "#IKXR3A", agent="issue")
    _seed_event(BASE_SEQ + 63, GITEE_RK, "#IKXR3C", agent="qa")

    d = client.get(f"/api/issues/{OWNER}/{REPO}/3/pipeline", headers=_headers(GITCODE_RK)).json()
    assert [s["seq"] for s in d["segments"]] == [BASE_SEQ + 61], \
        f"纯数字 #3 串入了 Gitee 事件：{[s['seq'] for s in d['segments']]}"


def test_detail_endpoint_events_scoped_per_ident():
    for num in ("IKXR3A", "IKXR3B"):
        _seed_issue(GITEE_RK, num)
    _seed_event(BASE_SEQ + 71, GITEE_RK, "#IKXR3A")

    d = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3A", headers=_headers(GITEE_RK)).json()
    assert [e["seq"] for e in d["events"]] == [BASE_SEQ + 71]
    assert [s["seq"] for s in d["pipeline"]["segments"]] == [BASE_SEQ + 71]
    assert d["events_count"] == 1

    d = client.get(f"/api/issues/{OWNER}/{REPO}/IKXR3B", headers=_headers(GITEE_RK)).json()
    assert d["events"] == []
    assert d["pipeline"]["segments"] == []
    assert d["events_count"] == 0



def test_repo_keys_of_prefixed_owner_is_single_prefixed_key():
    iss = _mod()
    keys = iss._repo_keys_of(f"gitee:{OWNER}", REPO)
    assert keys == [GITEE_RK], f"前缀路径应只有单键 {GITEE_RK}，实际 {keys}"


def test_prefixed_path_does_not_fan_out_to_bare_key_rows():
    _seed_issue(GITEE_RK, "IKXR3D")
    _seed_event(BASE_SEQ + 101, BARE_RK, "#IKXR3D")

    r = client.get(f"/api/issues/gitee:{OWNER}/{REPO}/IKXR3D/events",
                   headers=_headers(GITEE_RK))
    assert r.status_code == 200, r.text
    assert [e["seq"] for e in r.json()["events"]] == [], \
        f"前缀路径不应再命中裸键行：{r.json()['events']}"



def _seed_task(task_id, repo_key, issue_id, seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, skill, prompt, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-4341", 1, seq, issue_id, repo_key, "coding", "coding-cli",
             "prompt body", "running"))
        db.commit()


def _task_headers(task_id, repo_key):
    from src.kernel.auth_sdk import auth_token
    tk = auth_token.issue_session_token(session_key=task_id, repo_key=repo_key,
                                        agent_type="coding", user_id="")
    return {"Authorization": f"Bearer {tk}"}


def test_tasks_current_events_count_uses_full_ident():
    task_id = f"t4341-{uuid.uuid4().hex[:8]}"
    _seed_task(task_id, GITEE_RK, "#IKXR3A", BASE_SEQ + 111)
    _seed_event(BASE_SEQ + 111, GITEE_RK, "#IKXR3A")
    _seed_event(BASE_SEQ + 112, GITEE_RK, "#IKXR3A")
    _seed_event(BASE_SEQ + 113, GITEE_RK, "#IKXR3C")

    r = client.get("/api/tasks/current", headers=_task_headers(task_id, GITEE_RK))
    assert r.status_code == 200, r.text
    t = r.json()["task"]
    assert t["issue"]["issue_number"] == "IKXR3A"
    assert t["events_count"] == 2, f"events_count 未取到（随迁路径回退）：{t['events_count']}"
    assert t["latest_event"]["seq"] == BASE_SEQ + 112


def test_build_issue_context_alnum_ident_events_non_empty():
    from src.api.event_archive import build_issue_context
    _seed_event(BASE_SEQ + 121, GITEE_RK, "#IKXR3A")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET summary=? WHERE seq=?",
                  ("IKXR3A 处理完成", BASE_SEQ + 121))
        db.commit()

    ctx = build_issue_context(GITEE_RK, "IKXR3A")
    assert "Issue #IKXR3A 档案摘要" in ctx
    assert "IKXR3A 处理完成" in ctx, f"事件摘要为空（按裸编号查桶回退）：{ctx!r}"
    assert "IKXR3A 处理完成" not in build_issue_context(GITEE_RK, "IKXR3B")
