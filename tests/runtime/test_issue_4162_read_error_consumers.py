"""Issue #4162 切片⑦：读失败 sentinel 的全部消费点可区分（QA P2-2）。

QA 复审（PR #2081 note_id=203285990）判定：`{"__read_error__": []}` 只被
`get_issue_detail` / `get_issue_events` 识别，`issues list`(2667)、`issues_pipeline`(2930)、
`tasks.py:580`、`event_archive.py:215`、`_issue_title_map`(423) 仍把读失败当普通空分组
→ 列表卡片静默 0 事件、pipeline 可能 404、任务详情与档案上下文同样失真。

修法（QA 任选其一之「补齐全消费点」）：读失败从「键名约定」改为显式属性
`IssueEventGroups.read_failed`（dict 子类，既有 `.get()`/遍历消费点零改动），
五个消费点全部显式消费该标记：

- Seam 1 `GET /api/issues/{owner}/{repo}`（issues_list）：卡片带 `events_read_error`
- Seam 2 `GET /api/issues/{owner}/{repo}/{number}/pipeline`（issues_pipeline）：
  读失败不得伪装成 404，返回带 `events_read_error` 的 pipeline
- Seam 3 `GET /api/tasks/current`（tasks_current）：task 带 `events_read_error`
- 单元 seam：`_issue_title_map` 与 `event_archive.build_issue_context` 读失败须留痕
  （日志可区分），不得静默当「无事件」
- 单元 seam：`_group_read_failed` 对 dict 子类/普通 dict 的判据
"""
import os
import sys
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth.grape_account_db import create_grape_account
from src.kernel.auth_sdk import auth_token

OWNER, REPO = "issue4162", "readerr"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue4162_rd_t"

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
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username FROM grape_accounts WHERE username=?", (USERNAME,))
        row = c.fetchone()
        if row:
            _uid = {"id": row[0], "username": row[1]}
        else:
            acct = create_grape_account(USERNAME, email="", password="pw123",
                                        nickname=USERNAME, email_verified=True)
            assert acct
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
        for sql, arg in (("DELETE FROM events WHERE repo_key=?", REPO_KEY),
                         ("DELETE FROM issue WHERE repo_key=?", REPO_KEY),
                         ("DELETE FROM managed_repos WHERE repo_key=?", REPO_KEY),
                         ("DELETE FROM user_repos WHERE repo_key=?", REPO_KEY)):
            try:
                c.execute(sql, (arg,))
            except Exception:
                pass
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _insert_issue_card(number, status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) VALUES (?,?,?,?,?,?)",
            (_uid["id"], "", REPO_KEY, number, f"card-{number}", status))
        db.commit()


def _insert_event(issue_id, status="completed", entity_type=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, "
            "entity_type, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, "issue_opened", "issue", f"evt-{issue_id}", "s", status, entity_type, "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


def _failed_groups(issues_mod, **kw):
    """构造读失败返回值（显式属性，不再靠 magic key）。"""
    return issues_mod.IssueEventGroups(kw, read_failed=True)


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()


LIST_URL = f"/api/issues/{OWNER}/{REPO}"


class TestGroupReadFailedContract:
    def test_flag_carried_by_groups_object(self):
        import src.domains.runtime.routes.issues as issues_mod
        g = issues_mod.IssueEventGroups({"42": []}, read_failed=True)
        assert issues_mod._group_read_failed(g) is True
        assert g.get("42") == []          # 仍是 dict：既有消费点零改动
        assert list(g.items()) == [("42", [])]

    def test_plain_dict_is_not_read_failed(self):
        import src.domains.runtime.routes.issues as issues_mod
        assert issues_mod._group_read_failed({"85": []}) is False
        assert issues_mod._group_read_failed({}) is False

    def test_no_magic_key_in_group_output(self):
        import src.domains.runtime.routes.issues as issues_mod
        real = issues_mod._group_events_by_issue
        _insert_event("#42")
        g = real([REPO_KEY])
        assert "__read_error__" not in g


class TestIssuesListCards:
    def test_read_failure_marks_cards_distinguishable(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        _insert_issue_card("41")
        _insert_issue_card("42")
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        r = client.get(LIST_URL, headers=_headers)
        assert r.status_code == 200
        cards = r.json()["issues"]
        assert len(cards) >= 2
        for card in cards:
            if card.get("is_pr_event"):
                continue
            assert card.get("events_read_error") is True
            assert card.get("events_count") == 0

    def test_success_has_no_marker(self, monkeypatch):
        _insert_issue_card("41")
        _insert_event("#41")
        # mode=time 换缓存 key：列表接口带 5s 结果缓存，避免复用上一个用例的响应
        r = client.get(LIST_URL, params={"mode": "time"}, headers=_headers)
        assert r.status_code == 200
        cards = r.json()["issues"]
        card = [c for c in cards if str(c.get("number")) == "41"][0]
        assert card["events_count"] == 1
        assert "events_read_error" not in card


class TestIssuesPipeline:
    def test_read_failure_not_masqueraded_as_404(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        r = client.get(f"{LIST_URL}/42/pipeline", headers=_headers)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["events_read_error"] is True
        assert d["segments"] == []

    def test_read_failure_does_not_hide_archive_segments(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        monkeypatch.setattr(issues_mod, "_pipeline_from_archive",
                            lambda ks, num: {"issue": {"number": "42"}, "summary": "",
                                             "status": "completed",
                                             "segments": [{"seq": 1, "agent": "vod", "status": "completed"}]})
        r = client.get(f"{LIST_URL}/42/pipeline", headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["events_read_error"] is True
        assert len(d["segments"]) == 1

    def test_success_unknown_issue_still_404(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: issues_mod.IssueEventGroups({}, read_failed=False))
        r = client.get(f"{LIST_URL}/4242/pipeline", headers=_headers)
        assert r.status_code == 404


class TestTasksCurrent:
    def _mk_task(self, task_id, issue_id="#42"):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
                "repo_key, agent_type, skill, prompt, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task_id, "sess-r", 1, 102, issue_id, REPO_KEY, "coding", "coding-mattpocock",
                 "p", "running"))
            db.commit()

    def _tk(self, task_id):
        return auth_token.issue_session_token(session_key=task_id, repo_key=REPO_KEY,
                                              agent_type="coding", user_id=0)

    def test_read_failure_marks_task(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        task_id = f"t_{uuid.uuid4().hex[:8]}"
        self._mk_task(task_id)
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        r = client.get("/api/tasks/current", headers={"Authorization": f"Bearer {self._tk(task_id)}"})
        assert r.status_code == 200
        t = r.json()["task"]
        assert t["events_read_error"] is True
        assert t["events_count"] == 0

    def test_success_has_no_marker(self):
        task_id = f"t_{uuid.uuid4().hex[:8]}"
        self._mk_task(task_id)
        _insert_event("#42")
        r = client.get("/api/tasks/current", headers={"Authorization": f"Bearer {self._tk(task_id)}"})
        assert r.status_code == 200
        t = r.json()["task"]
        assert t["events_count"] == 1
        assert "events_read_error" not in t


class TestSilentConsumersNowLoud:
    def test_issue_title_map_logs_read_failure(self, monkeypatch, caplog):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        import logging
        with caplog.at_level(logging.WARNING):
            titles = issues_mod._issue_title_map([REPO_KEY])
        assert titles == {}
        assert any("读失败" in rec.message or "read failed" in rec.message
                   for rec in caplog.records), "读失败必须留痕，不得静默成空标题表"

    def test_event_archive_context_logs_read_failure(self, monkeypatch, caplog):
        import src.domains.runtime.routes.issues as issues_mod
        import src.api.event_archive as archive_mod
        monkeypatch.setattr(issues_mod, "_group_events_by_issue",
                            lambda ks, numbers=None: _failed_groups(issues_mod))
        monkeypatch.setattr(archive_mod, "load_event_json", lambda rk, num: None)
        import logging
        with caplog.at_level(logging.WARNING):
            out = archive_mod.build_issue_context(REPO_KEY, "42")
        assert out == ""
        assert any("读失败" in rec.message or "read failed" in rec.message
                   for rec in caplog.records), "档案上下文不得把读失败静默当无事件"

class TestDocsDescribeReadErrorContract:
    """文档必须写明三处出口的可区分标识（否则调用方无从判定）。"""

    def _read(self, name):
        from pathlib import Path
        return (Path(ROOT) / "help" / "api" / name).read_text(encoding="utf-8")

    def test_issues_doc_covers_list_detail_pipeline(self):
        text = self._read("11-issues.md")
        assert text.count("events_read_error") >= 3
        assert "不伪装 404" in text

    def test_tasks_doc_covers_current(self):
        text = self._read("01-tasks.md")
        assert "events_read_error" in text
