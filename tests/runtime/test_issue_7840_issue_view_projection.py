import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth.grape_account_db import create_grape_account

OWNER, REPO = "issue7840", "viewprojection"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue7840_t"
NUM = "7840"

client = TestClient(app)

_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)


def setup_module():
    global _uid, _headers
    from src.api import db_setup
    try:
        db_setup.init_database()
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username FROM grape_accounts WHERE username=?", (USERNAME,))
        row = c.fetchone()
        if row:
            _uid = {"id": row[0], "username": row[1]}
        else:
            acct = create_grape_account(USERNAME, email="", password="pw123",
                                        nickname=USERNAME, email_verified=True)
            assert acct, f"create test user {USERNAME} failed"
            _uid = {"id": acct["id"], "username": acct["username"]}
    _headers["Authorization"] = f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) VALUES (?,?,1,1)",
            (_uid["id"], REPO_KEY))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        for table in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _reset():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        for table in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


def _seed_issue(number=NUM, stage="coding", status="processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, stage) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_uid["id"], "grape_bot", REPO_KEY, number, f"Issue #{number}", status, stage))
        issue_id = c.lastrowid
        db.commit()
        return issue_id


def _insert_event(number=NUM, agent="coding", status="completed",
                  summary="coding done", result="", failure_info=None,
                  payload="{}", title=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, "
            "status, entity_type, payload, result, failure_info) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, f"#{number}", "a2a_event", agent, title or f"{agent}-evt",
             summary, status, "", payload, result,
             json.dumps(failure_info, ensure_ascii=False) if failure_info is not None else ""))
        seq = c.lastrowid
        db.commit()
        return seq


def _insert_task(seq, task_id_suffix="coding", status="completed", result_text=""):
    task_id = f"t_7840_{seq}_{task_id_suffix}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, result_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, f"sess_{task_id}", 1, seq, f"#{NUM}", REPO_KEY, task_id_suffix,
             "prompt", status, result_text))
        db.commit()
        return task_id


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
PIPELINE_URL = f"{DETAIL_URL}/pipeline"


def _json(r):
    assert r.status_code == 200, r.text
    return r.json()


class TestDefaultCompatibility:
    def test_default_responses_keep_full_payload(self):
        issue_id = _seed_issue()
        result = json.dumps({
            "conclusion": "验收通过 v1.2.3",
            "issue_summary": "SRE 验收通过",
            "result_text": "full body " * 400,
        }, ensure_ascii=False)
        seq = _insert_event(result=result, summary="sre summary", payload=json.dumps({
            "files": ["a.py"], "guard_impact": {"level": "low"}}),
            failure_info={"error_code": "E_TIMEOUT", "error_type": "Timeout",
                          "progress": "p" * 600}, status="failed")
        _insert_task(seq, result_text=result, status="failed")

        detail = _json(client.get(DETAIL_URL, headers=_headers))
        ev = detail["events"][0]
        assert ev["result"] == result
        assert ev["failure_info"]["progress"] == "p" * 600
        seg = detail["pipeline"]["segments"][0]
        assert "issue_summary" in seg["output"]
        assert seg["output"]["failure_info"]["progress"] == "p" * 600

        pipe = _json(client.get(PIPELINE_URL, headers=_headers))
        assert "progress" in pipe["segments"][0]["output"]["failure_info"]

        pdetail = _json(client.get(f"/api/issues/{issue_id}/pipeline", headers=_headers))
        assert pdetail["events"][0]["files"] == ["a.py"]
        assert "summary" not in pdetail


class TestSummaryMode:
    def test_detail_summary_drops_duplicate_bodies_and_progress(self):
        _seed_issue()
        long_body = "X" * 2000
        result = json.dumps({
            "conclusion": "验收通过 v1.2.3",
            "issue_summary": "SRE 验收通过" + "Y" * 100,
            "result_text": long_body,
        }, ensure_ascii=False)
        seq = _insert_event(result=result, summary="sre summary",
                            failure_info={"error_code": "E_TIMEOUT",
                                          "error_type": "Timeout",
                                          "message": "boom " * 100,
                                          "progress": "p" * 600},
                            status="failed")
        _insert_task(seq, result_text=result, status="failed")

        full = _json(client.get(DETAIL_URL, headers=_headers))
        compact = _json(client.get(f"{DETAIL_URL}?summary=true", headers=_headers))

        ev = compact["events"][0]
        assert set(ev) <= {"seq", "event_type", "status", "conclusion", "failure_info"}
        assert ev["seq"] == seq
        assert ev["event_type"] == "a2a_event"
        assert ev["status"] == "failed"
        assert ev["conclusion"] == "验收通过 v1.2.3"
        assert ev["failure_info"] == {"error_code": "E_TIMEOUT"}
        assert "result" not in ev
        assert long_body not in json.dumps(compact, ensure_ascii=False)
        assert "p" * 600 not in json.dumps(compact, ensure_ascii=False)

        seg = compact["pipeline"]["segments"][0]
        assert set(seg) <= {"seq", "agent", "event_type", "status", "seq_source",
                            "finish_reason", "terminal", "stalled", "output"}
        out = seg["output"]
        assert set(out) <= {"conclusion", "issue_summary", "task_ref",
                            "result_ref", "failure_info"}
        assert out["conclusion"]
        assert out["task_ref"]["task_status"] == "failed"
        assert out["result_ref"]["status"] == "available"
        assert out["failure_info"] == {"error_code": "E_TIMEOUT"}
        assert "progress" not in json.dumps(seg, ensure_ascii=False)
        assert len(json.dumps(compact, ensure_ascii=False)) < len(
            json.dumps(full, ensure_ascii=False)) / 2

    def test_pipeline_summary_and_observability_progress_trim(
            self, monkeypatch):
        _seed_issue()
        seq = _insert_event(
            failure_info={"error_code": "E_FAIL", "progress": "q" * 500},
            status="failed")
        _insert_task(seq, status="failed", result_text="failed body")

        def _obs(repo_keys, events, terminal=False):
            return {"available": True, "blocked": False,
                    "progress": {"last_log": "L" * 500, "effective_progress": {"count": 1}}}
        monkeypatch.setattr(
            "src.domains.runtime.pipeline_status.load_pipeline_observability", _obs)

        full = _json(client.get(PIPELINE_URL, headers=_headers))
        compact = _json(client.get(f"{PIPELINE_URL}?summary=true", headers=_headers))
        assert full["segments"][0]["output"]["failure_info"]["progress"] == "q" * 500
        assert full["observability"]["progress"]["last_log"] == "L" * 500
        seg = compact["segments"][0]
        assert seg["output"]["failure_info"] == {"error_code": "E_FAIL"}
        assert "q" * 500 not in json.dumps(compact, ensure_ascii=False)
        assert "task_ref" in seg["output"] and "result_ref" in seg["output"]
        trimmed = compact["observability"]["progress"]["last_log"]
        assert len(trimmed) == 243 and trimmed.endswith("...")
        assert compact["observability"]["progress"]["effective_progress"] == {"count": 1}

    def test_archive_segments_summary_keeps_only_summary_and_refs(
            self, monkeypatch):
        _seed_issue()
        archive = {
            "issue": {"number": int(NUM)},
            "summary": "archive summary",
            "status": "completed",
            "pipeline": [{
                "seq": 9001, "agent": "coding", "event_type": "a2a_event",
                "status": "completed", "runtime": "r", "skill": "s",
                "output": {
                    "conclusion": "archive conclusion",
                    "issue_summary": "archive summary",
                    "next_step": "next " * 100,
                    "actions": ["a" * 200],
                    "artifacts": ["b" * 200],
                    "progress": "z" * 500,
                },
            }],
        }
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: archive)
        full = _json(client.get(PIPELINE_URL, headers=_headers))
        compact = _json(client.get(f"{PIPELINE_URL}?summary=true", headers=_headers))
        assert full["segments"][0]["output"]["actions"] == ["a" * 200]
        seg = compact["segments"][0]
        assert seg["output"]["conclusion"] == "archive conclusion"
        assert "actions" not in seg["output"]
        assert "artifacts" not in seg["output"]
        assert "next_step" not in seg["output"]
        assert "logs" not in seg
        assert "z" * 500 not in json.dumps(compact, ensure_ascii=False)

    def test_pipeline_detail_summary_projects_events_and_nodes_latest_event(
            self, monkeypatch):
        issue_id = _seed_issue()
        seq = _insert_event(summary="long summary " + "S" * 400,
                            payload=json.dumps({"files": ["x.py"]}))
        monkeypatch.setattr(
            "src.domains.mgmt.pipeline_config.get_pipeline_config",
            lambda scene_id, repo_key=None: {"nodes": [{"id": "coding", "name": "Coding"}]})
        full = _json(client.get(f"/api/issues/{issue_id}/pipeline", headers=_headers))
        compact = _json(client.get(
            f"/api/issues/{issue_id}/pipeline?summary=true", headers=_headers))
        assert full["events"][0]["files"] == ["x.py"]
        ev = compact["events"][0]
        assert set(ev) <= {"seq", "event_type", "status", "conclusion", "failure_info"}
        assert ev["seq"] == seq
        assert len(ev["conclusion"]) <= 243
        assert "files" not in ev
        node_ev = compact["nodes"][0]["latest_event"]
        assert set(node_ev) <= {"seq", "event_type", "status", "conclusion", "failure_info"}
        assert node_ev["seq"] == seq

    def test_33_event_sample_summary_significantly_smaller(self):
        _seed_issue()
        for i in range(33):
            _insert_event(
                agent="coding", summary=f"event {i}",
                result=json.dumps({
                    "conclusion": f"conclusion {i}",
                    "result_text": "body " * 600,
                }, ensure_ascii=False),
                failure_info={"error_code": "E_X", "progress": "p" * 700})
        full = client.get(DETAIL_URL, headers=_headers).text
        compact = client.get(f"{DETAIL_URL}?summary=true", headers=_headers).text
        assert len(full) > 50000
        assert len(compact) < len(full) * 0.25


class TestFieldsAllowlist:
    def test_detail_fields_events_only(self):
        _seed_issue()
        _insert_event(status="failed", result="full result body",
                      failure_info={"error_code": "E1", "progress": "p" * 300})
        base = _json(client.get(DETAIL_URL, headers=_headers))
        filtered = _json(client.get(
            f"{DETAIL_URL}?fields=events.seq,events.status,events.failure_info.error_code",
            headers=_headers))
        assert filtered["events"] == [{
            "seq": base["events"][0]["seq"],
            "status": "failed",
            "failure_info": {"error_code": "E1"},
        }]
        assert filtered["pipeline"]["segments"] == base["pipeline"]["segments"]

    def test_pipeline_fields_segments_only(self):
        _seed_issue()
        _insert_event(result="full result body")
        full = _json(client.get(PIPELINE_URL, headers=_headers))
        filtered = _json(client.get(
            f"{PIPELINE_URL}?fields=segments.seq,segments.output.conclusion",
            headers=_headers))
        assert filtered["segments"] == [{
            "seq": full["segments"][0]["seq"],
            "output": {"conclusion": full["segments"][0]["output"]["conclusion"]},
        }]

    def test_summary_with_fields_further_trims(self):
        _seed_issue()
        _insert_event(result=json.dumps({"conclusion": "C1"}, ensure_ascii=False),
                      failure_info={"error_code": "E1"})
        out = _json(client.get(
            f"{DETAIL_URL}?summary=true&fields=events.seq,events.conclusion",
            headers=_headers))
        assert out["events"] == [{"seq": out["events"][0]["seq"], "conclusion": "C1"}]

    def test_invalid_fields_return_400_on_all_three_endpoints(self):
        issue_id = _seed_issue()
        for url in (DETAIL_URL, PIPELINE_URL, f"/api/issues/{issue_id}/pipeline"):
            r = client.get(f"{url}?fields=events.bogus,segments.output.nope",
                           headers=_headers)
            assert r.status_code == 400, r.text
            detail = r.json()["detail"]
            assert detail["error_code"] == "INVALID_FIELDS"
            assert detail["invalid_fields"] == ["events.bogus", "segments.output.nope"]
            assert detail["allowed_fields"]

    def test_invalid_field_group_and_empty_path_return_400(self):
        _seed_issue()
        for raw in ("bogus.field", "events", "events.", "events.seq,"):
            r = client.get(f"{DETAIL_URL}?fields={raw}", headers=_headers)
            if raw in ("events", "events.seq,"):
                assert r.status_code == 200, (raw, r.text)
            else:
                assert r.status_code == 400, (raw, r.text)