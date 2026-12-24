"""Issue #7025 — 反馈建单写 `issue_url` + 只读回填。

缺陷：`POST /api/feedback` 的 INSERT 列集不含 `issue_url`，只有「反馈另开新单」的
转换器会回写它；反馈本就挂在既有 Issue（agent 反馈常态）时 url 恒空，列表显示
「有单号无链接」。本用例锁定：

- 建单侧：上下文带 issue_number 且 repo_key 可解析 → 入库 url = repo_issue_url()；
  repo_key 解析不出平台卡 → 空串（保持「未转换」哨兵语义，绝不写 NULL）；
- 只读侧：历史行 `issue_url=''` 且 repo_key+issue_number 有值 → mine / list 现算
  回填，库里保持空串（转换器 claim / release / mark_converted 的独占哨兵）；
  已有非空 url 的行原样返回。
"""
import os
import uuid
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
import src.domains.mgmt.routes.feedback as fb
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)


def _user():
    return grape_account_db.create_grape_account(
        f"fburi_{uuid.uuid4().hex[:6]}", email=None, password="pw")


def _jwt(user):
    return create_access_token(user["id"], user["username"],
                               grape_account_db.get_token_version(user["id"]))


def _admin_jwt():
    from src.domains.mgmt.admin.db import get_admin_token_version
    name = f"adm_uri_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, get_admin_token_version(aid), "", "admin"), aid


def _cleanup(*fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


def _insert_legacy(user_id, username, repo_key, issue_number, issue_url="",
                   source="user", skill_scope="", feedback_kind=""):
    """历史行：有单号、url 为空（模拟 806 行存量）。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "issue_url, issue_number, skill_scope, feedback_kind, is_deleted) "
            "VALUES (?,?,?,?,?,?, 'open', ?, ?,?,?,?,0)",
            (user_id, username, "bug", f"legacy-{uuid.uuid4().hex[:6]}", "d",
             repo_key, source, issue_url, issue_number, skill_scope, feedback_kind))
        db.commit()
        return c.lastrowid


def _db_issue_url(fid):
    with db_lock:
        return db.execute("SELECT issue_url FROM user_feedback WHERE id=?", (fid,)).fetchone()[0]


def _ctx(repo_key, issue_number):
    return {
        "repo_key": repo_key, "event_seq": 1, "issue_id": 42,
        "issue_number": issue_number, "agent_type": "coding",
        "task": None, "skill": {}, "fail_summary": '',
    }


class TestSubmitWritesIssueUrl:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def _submit(self, **kw):
        body = {"category": "bug", "title": f"uri-{uuid.uuid4().hex[:6]}",
                "description": "d", "event_seq": 1}
        body.update(kw)
        return client.post("/api/feedback", json=body, headers=self.hdr)

    def test_context_issue_writes_resolved_url(self):
        ctx = _ctx("gitcode:o/r", "123")
        with mock.patch.object(fb, "_collect_feedback_context", return_value=ctx):
            r = self._submit()
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _db_issue_url(fid) == "https://gitcode.com/o/r/issues/123"

    def test_unresolvable_repo_key_stores_empty_not_null(self):
        """平台卡缺失 → 空串（未转换哨兵），不写 NULL。"""
        ctx = _ctx("nosuchplatform:o/r", "9")
        with mock.patch.object(fb, "_collect_feedback_context", return_value=ctx):
            r = self._submit()
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _db_issue_url(fid) == ""

    def _submit_agent(self, ctx, token_ctx, feedback_kind=""):
        with mock.patch.object(fb, "is_worker_session", return_value=True), \
             mock.patch.object(fb, "_resolve_token_task_context", return_value=token_ctx), \
             mock.patch.object(fb, "_collect_feedback_context", return_value=ctx):
            return self._submit(feedback_kind=feedback_kind)

    def test_official_agent_feedback_keeps_url_empty(self):
        """官方技能反馈不预填当前任务 Issue 链接（其链接由官方单回写）。"""
        ctx = _ctx("gitcode:o/r", "123")
        ctx["skill"] = {"skill_id": 1, "skill_name": "grape-cli", "skill_scope": "official"}
        tok = {"repo_key": "gitcode:o/r", "task_id": "", "event_seq": 1,
               "agent_type": "coding", "skill_id": 1, "skill_name": "grape-cli",
               "skill_scope": "official"}
        r = self._submit_agent(ctx, tok)
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _db_issue_url(fid) == ""

    def test_cli_kind_agent_feedback_keeps_url_empty(self):
        """feedback_kind=cli 同属官方支路，不预填当前任务 Issue 链接。"""
        ctx = _ctx("gitcode:o/r", "123")
        ctx["skill"] = {"skill_id": 2, "skill_name": "sk", "skill_scope": "repo"}
        tok = {"repo_key": "gitcode:o/r", "task_id": "", "event_seq": 1,
               "agent_type": "coding", "skill_id": 2, "skill_name": "sk",
               "skill_scope": "repo"}
        r = self._submit_agent(ctx, tok, feedback_kind="cli")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _db_issue_url(fid) == ""


class TestReadOnlyBackfill:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.hdr_admin, self.aid = _admin_jwt()
        self.hdr_admin = {"Authorization": f"Bearer {self.hdr_admin}"}
        self.repo = f"gitcode:o/r-{uuid.uuid4().hex[:6]}"
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)
        with db_lock:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (self.aid,))
            db.commit()

    def _mine_item(self, fid):
        mine = client.get("/api/feedback/mine", headers=self.hdr).json()
        return next(it for it in mine["items"] if it["id"] == fid)

    def _list_item(self, fid):
        lst = client.get("/api/feedback/list", headers=self.hdr_admin).json()
        return next(it for it in lst["items"] if it["id"] == fid)

    def test_legacy_row_backfilled_in_mine_and_list(self):
        fid = _insert_legacy(self.user["id"], self.user["username"], self.repo, "321")
        self.fids.append(fid)
        want = fb._feedback_issue_url(self.repo, "321")
        assert want

        assert self._mine_item(fid)["issue_url"] == want
        assert self._list_item(fid)["issue_url"] == want
        # 只读路径不写库：占位哨兵必须仍是空串
        assert _db_issue_url(fid) == ""

    def test_existing_url_not_rewritten(self):
        keep = "https://example.invalid/custom/1"
        fid = _insert_legacy(self.user["id"], self.user["username"], self.repo, "321",
                             issue_url=keep)
        self.fids.append(fid)
        assert self._mine_item(fid)["issue_url"] == keep
        assert self._list_item(fid)["issue_url"] == keep
        assert _db_issue_url(fid) == keep

    def test_official_rows_not_backfilled(self):
        """官方支路不拿当前任务 Issue 回填（其链接来自官方单，非本仓 Issue）。"""
        fid = _insert_legacy(self.user["id"], self.user["username"], self.repo, "321",
                             source="agent", skill_scope="official")
        self.fids.append(fid)
        assert self._mine_item(fid)["issue_url"] == ""
        assert self._list_item(fid)["issue_url"] == ""
        assert _db_issue_url(fid) == ""

    def test_cli_kind_rows_not_backfilled(self):
        """feedback_kind=cli 同属官方支路，同样不回填。"""
        fid = _insert_legacy(self.user["id"], self.user["username"], self.repo, "321",
                             source="agent", skill_scope="repo", feedback_kind="cli")
        self.fids.append(fid)
        assert self._mine_item(fid)["issue_url"] == ""
        assert self._list_item(fid)["issue_url"] == ""
