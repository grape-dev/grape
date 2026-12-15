"""Issue #6537: events detail/list 补齐引擎归因结构化字段（runtime_id / engine_type）。

Seam（公开接口）：
- `GET /api/events/detail/{seq}`（operation_id=events_detail）：runtime_id 非 null、
  engine_type 为 descriptor canonical（atomcode/codearts/codearts-acp）、顶层 task_id
  与 list 一致；历史无任务事件为 null 且不报错。
- `GET /api/events/{owner}/{repo}`（operation_id=events_list）：行回显 runtime_id /
  engine_type，支持 engine_type / runtime_id 过滤，codearts 与 codearts-acp 前缀相同
  仍可区分（不靠字符串前缀推断）。
"""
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

OWNER, REPO = "issue6537", "enginetest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue6537_t"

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
    global _uid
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
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers["Authorization"] = f"Bearer {_token}"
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
        c.execute("DELETE FROM agent_runtimes WHERE provider='issue6537'")
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _clear():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_runtimes WHERE provider='issue6537'")
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _engine(name):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, provider) "
            "VALUES (?,?,0,'online','issue6537')",
            (name, name))
        rid = c.lastrowid
        db.commit()
    return rid


def _event(issue_id, agent_type="coding", status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, payload) "
            "VALUES (?,?,?,?,?,?,?,'{}')",
            (REPO_KEY, issue_id, "a2a_event", agent_type, f"evt-{issue_id or 'none'}", "s", status))
        seq = c.lastrowid
        db.commit()
    return seq


def _task(seq, runtime_id, task_id, created_at=None):
    with db_lock:
        c = db.cursor()
        if created_at is None:
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, agent_type, prompt) "
                "VALUES (?,?,?,?,?,?,?)",
                (task_id, f"sess-{task_id}", runtime_id, seq, REPO_KEY, "coding", "p"))
        else:
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, agent_type, prompt, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (task_id, f"sess-{task_id}", runtime_id, seq, REPO_KEY, "coding", "p", created_at))
        db.commit()
    return task_id


LIST_URL = f"/api/events/{OWNER}/{REPO}"
DETAIL_URL = "/api/events/detail/{}"


@pytest.fixture(autouse=True)
def _seed():
    _clear()
    yield
    _clear()


class TestDetailEngineAttribution:
    def test_detail_backfills_runtime_id_engine_type_and_task_id(self):
        rid = _engine("atomcode")
        seq = _event("#1")
        _task(seq, rid, "task-1")

        r = client.get(DETAIL_URL.format(seq), headers=_headers)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["runtime_id"] == rid
        assert d["engine_type"] == "atomcode"
        assert d["task_id"] == "task-1"

    def test_detail_distinguishes_codearts_and_codearts_acp(self):
        rid_ca = _engine("codearts")
        rid_acp = _engine("codearts-acp")
        seq_ca = _event("#2")
        seq_acp = _event("#3")
        _task(seq_ca, rid_ca, "task-ca")
        _task(seq_acp, rid_acp, "task-acp")

        d1 = client.get(DETAIL_URL.format(seq_ca), headers=_headers).json()
        d2 = client.get(DETAIL_URL.format(seq_acp), headers=_headers).json()
        assert d1["engine_type"] == "codearts"
        assert d2["engine_type"] == "codearts-acp"
        assert d1["runtime_id"] == rid_ca
        assert d2["runtime_id"] == rid_acp

    def test_detail_cloud_four_segment_name_normalizes_first_segment(self):
        rid = _engine("hermes:hermes-git-acp:s2:4")
        seq = _event("#4")
        _task(seq, rid, "task-cloud")

        d = client.get(DETAIL_URL.format(seq), headers=_headers).json()
        assert d["runtime_id"] == rid
        assert d["engine_type"] == "hermes"

    def test_detail_cloud_first_segment_wins_over_template_segment(self):
        rid = _engine("opencode:hermes-git-acp:s2:1")
        seq = _event("#4b")
        _task(seq, rid, "task-cloud-mixed")

        d = client.get(DETAIL_URL.format(seq), headers=_headers).json()
        assert d["runtime_id"] == rid
        assert d["engine_type"] == "opencode"

    def test_detail_historical_event_null_does_not_error(self):
        seq = _event("#4")
        r = client.get(DETAIL_URL.format(seq), headers=_headers)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["runtime_id"] is None
        assert d["engine_type"] == ""
        assert d["task_id"] == ""


class TestListEngineAttribution:
    def test_list_rows_echo_engine_fields(self):
        rid = _engine("atomcode")
        seq = _event("#5")
        _task(seq, rid, "task-5")

        r = client.get(LIST_URL, headers=_headers)
        assert r.status_code == 200, r.text
        row = next(e for e in r.json()["events"] if e["seq"] == seq)
        assert row["runtime_id"] == rid
        assert row["engine_type"] == "atomcode"
        assert row["task_id"] == "task-5"

    def test_list_engine_type_filter(self):
        rid_atom = _engine("atomcode")
        rid_ca = _engine("codearts")
        rid_acp = _engine("codearts-acp")
        seq_atom = _event("#6")
        seq_ca = _event("#7")
        seq_acp = _event("#8")
        _task(seq_atom, rid_atom, "t-atom")
        _task(seq_ca, rid_ca, "t-ca")
        _task(seq_acp, rid_acp, "t-acp")

        d = client.get(LIST_URL, params={"engine_type": "codearts"}, headers=_headers).json()
        ids = {e["seq"] for e in d["events"]}
        assert ids == {seq_ca}, "codearts filter must exclude codearts-acp"
        assert d["total"] == 1

        d_acp = client.get(LIST_URL, params={"engine_type": "codearts-acp"}, headers=_headers).json()
        assert {e["seq"] for e in d_acp["events"]} == {seq_acp}

        d_atom = client.get(LIST_URL, params={"engine_type": "atomcode"}, headers=_headers).json()
        assert {e["seq"] for e in d_atom["events"]} == {seq_atom}

    def test_list_cloud_four_segment_echo_and_filter(self):
        rid_hermes = _engine("hermes:hermes-git-acp:s2:4")
        rid_acp = _engine("codearts-acp:codearts-acp-tpl:s2:7")
        seq_hermes = _event("#12")
        seq_acp = _event("#13")
        _task(seq_hermes, rid_hermes, "t-cloud-hermes")
        _task(seq_acp, rid_acp, "t-cloud-acp")

        d = client.get(LIST_URL, headers=_headers).json()
        row_hermes = next(e for e in d["events"] if e["seq"] == seq_hermes)
        row_acp = next(e for e in d["events"] if e["seq"] == seq_acp)
        assert row_hermes["engine_type"] == "hermes"
        assert row_hermes["runtime_id"] == rid_hermes
        assert row_acp["engine_type"] == "codearts-acp"
        assert row_acp["runtime_id"] == rid_acp

        d_h = client.get(LIST_URL, params={"engine_type": "hermes"}, headers=_headers).json()
        assert {e["seq"] for e in d_h["events"]} == {seq_hermes}

        d_ca = client.get(LIST_URL, params={"engine_type": "codearts"}, headers=_headers).json()
        assert seq_acp not in {e["seq"] for e in d_ca["events"]}, \
            "codearts filter must not swallow codearts-acp cloud engine"

        d_acp = client.get(LIST_URL, params={"engine_type": "codearts-acp"}, headers=_headers).json()
        assert {e["seq"] for e in d_acp["events"]} == {seq_acp}

    def test_list_runtime_id_filter(self):
        rid1 = _engine("atomcode")
        rid2 = _engine("hermes")
        seq1 = _event("#9")
        seq2 = _event("#10")
        _task(seq1, rid1, "t-9")
        _task(seq2, rid2, "t-10")

        d = client.get(LIST_URL, params={"runtime_id": rid1}, headers=_headers).json()
        assert d["total"] == 1
        assert d["events"][0]["seq"] == seq1
        assert d["events"][0]["runtime_id"] == rid1

    def test_list_historical_event_nulls(self):
        seq = _event("#11")
        d = client.get(LIST_URL, headers=_headers).json()
        row = next(e for e in d["events"] if e["seq"] == seq)
        assert row["runtime_id"] is None
        assert row["engine_type"] == ""

    def test_list_engine_type_unknown_value_is_literal_not_wildcard(self):
        rid = _engine("hermes:hermes-git-acp:s2:4")
        seq = _event("#14")
        _task(seq, rid, "t-esc")

        # 未注册值原样进 LIKE 模式：`%`/`_` 必须按字面量匹配（ESCAPE '|'），
        # 否则 % 变成通配符、匹配到带冒号的云四段名。
        for probe in ("%", "code%", "_", "hermes%:"):
            d = client.get(LIST_URL, params={"engine_type": probe}, headers=_headers).json()
            assert d["total"] == 0, probe
            assert d["events"] == [], probe

    def test_detail_task_id_matches_list_when_tasks_share_created_second(self):
        rid = _engine("atomcode")
        seq = _event("#15")
        same_second = "2026-01-01 00:00:00"
        _task(seq, rid, "task-a", created_at=same_second)
        _task(seq, rid, "task-b", created_at=same_second)

        d = client.get(DETAIL_URL.format(seq), headers=_headers).json()
        row = next(e for e in client.get(LIST_URL, headers=_headers).json()["events"] if e["seq"] == seq)
        # 同秒多任务：detail 与 list 同用 created_at DESC, id DESC，均取 id 最大的 task-b
        assert row["task_id"] == "task-b"
        assert d["task_id"] == row["task_id"]
