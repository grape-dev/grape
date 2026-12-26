"""Issue #7527 — 技能类反馈闭环：resolved 必须关联 Issue，批量转单同步回填 issue_url。

覆盖三条路径（issue_url 非空且与 issue_number 一致）：
- 新建单：转换器建单后组内每条回写同源 url/number；
- 挂既有单：状态接口带 issue_url/issue_number 挂接后 resolved；转换器复用同标题开放单；
- 批量转单：admin 批量挂接接口为每条反馈写入同源 url/number；
- 历史回填：显式映射脚本 dry-run/apply，不猜测来源仓同号单。
"""
import os
import uuid
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.db_setup import init_database
from src.api.main import app
import src.api.feedback_issue_converter as conv
import src.domains.mgmt.routes.feedback as fb
from src.domains.mgmt import public as mgmt_public
from src.domains.mgmt.feedback_issue_backfill import (
    apply_feedback_issue_url_backfill,
    plan_feedback_issue_url_backfill,
)
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock, reset_db_connection

init_database()
client = TestClient(app)


def _admin_jwt():
    name = f"adm7527_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, 0, "", "admin"), aid


def _insert_feedback(repo_key="gitcode:o/r", source="agent", skill_name="sk",
                     skill_scope="repo", status="open", issue_url="", issue_number="",
                     handler_remark="", task_id="", title=None, issue_id=None,
                     skill_id=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "task_id, skill_id, skill_name, skill_scope, issue_url, issue_number, issue_id, "
            "handler_remark, is_deleted) "
            "VALUES (0, '', 'bug', ?, 'desc', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (title or f"t-{uuid.uuid4().hex[:6]}", repo_key, status, source,
             task_id, (skill_id if skill_id is not None else (1 if skill_name else None)),
             skill_name, skill_scope,
             issue_url, issue_number, issue_id, handler_remark))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


def _row(fid):
    with db_lock:
        return db.execute(
            "SELECT status, issue_url, issue_number FROM user_feedback WHERE id=?",
            (fid,)).fetchone()


class TestSkillResolvedGuardAndExistingLink:
    def setup_method(self):
        self.repo = f"gitcode:o/r-{uuid.uuid4().hex[:6]}"
        token, self.aid = _admin_jwt()
        self.hdr = {"Authorization": f"Bearer {token}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)
        with db_lock:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (self.aid,))
            db.commit()

    def _insert(self, **kw):
        kw.setdefault("repo_key", self.repo)
        fid = _insert_feedback(**kw)
        self.fids.append(fid)
        return fid

    def test_skill_resolved_with_remark_only_rejected(self):
        fid = self._insert(skill_name="analysis-persist", handler_remark="")
        r = client.put(f"/api/feedback/{fid}/status", json={
            "status": "resolved",
            "handler_remark": "技能自身问题（analysis-persist）：按技能问题闭环，未在代码仓建 issue",
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is False
        assert body.get("code") == "ISSUE_LINK_REQUIRED"
        assert _row(fid) == ("open", "", "")

    def test_skill_resolved_with_existing_issue_url_succeeds(self):
        fid = self._insert(skill_name="analysis-persist")
        url = f"https://gitcode.com/o/r-{uuid.uuid4().hex[:4]}/issues/77"
        with mock.patch.object(fb, "load_issue_state", return_value=("", "", False)):
            r = client.put(f"/api/feedback/{fid}/status", json={
                "status": "resolved", "issue_url": url,
            }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is True
        assert body["issue_url"] == url and body["issue_number"] == "77"
        status, stored_url, stored_num = _row(fid)
        assert status == "resolved"
        assert stored_url == url and stored_num == "77"

    def test_skill_resolved_with_issue_number_and_repo_key_derives_url(self):
        fid = self._insert(skill_name="analysis-plan")
        want = fb._feedback_issue_url(self.repo, "88")
        assert want and want.endswith("/issues/88")
        with mock.patch.object(fb, "load_issue_state", return_value=("", "", False)):
            r = client.put(f"/api/feedback/{fid}/status", json={
                "status": "resolved", "issue_number": "88", "issue_repo_key": self.repo,
            }, headers=self.hdr)
        assert r.status_code == 200, r.text
        assert r.json().get("success") is True
        status, stored_url, stored_num = _row(fid)
        assert status == "resolved"
        assert stored_url == want and stored_num == "88"

    def test_mismatched_issue_url_and_number_rejected(self):
        fid = self._insert(skill_name="analysis-plan")
        r = client.put(f"/api/feedback/{fid}/status", json={
            "status": "resolved",
            "issue_url": "https://gitcode.com/o/r/issues/91",
            "issue_number": "92",
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is False
        assert body.get("code") == "ISSUE_LINK_MISMATCH"
        assert _row(fid) == ("open", "", "")

    def test_non_skill_unlinked_resolved_still_allowed(self):
        fid = self._insert(skill_name="", skill_scope="", source="user")
        r = client.put(f"/api/feedback/{fid}/status", json={"status": "resolved"},
                       headers=self.hdr)
        assert r.status_code == 200, r.text
        assert r.json().get("success") is True
        assert _row(fid)[0] == "resolved"


class TestBatchLinkIssue:
    def setup_method(self):
        token, self.aid = _admin_jwt()
        self.hdr = {"Authorization": f"Bearer {token}"}
        self.aid = self.aid
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)
        with db_lock:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (self.aid,))
            db.commit()

    def test_batch_link_writes_same_source_url_and_number(self):
        for _ in range(3):
            self.fids.append(_insert_feedback(
                repo_key="gitcode:source/repo", skill_name="analysis-persist"))
        url = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7515")
        assert url.endswith("/issues/7515")
        r = client.post("/api/feedback/link-issue", json={
            "feedback_ids": self.fids, "issue_url": url,
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is True and body.get("updated") == 3
        for fid in self.fids:
            _, stored_url, stored_num = _row(fid)
            assert stored_url == url and stored_num == "7515"
        # 列表回显与库内一致
        listed = client.get("/api/feedback/list?size=100", headers=self.hdr).json()["items"]
        by_id = {it["id"]: it for it in listed}
        for fid in self.fids:
            assert by_id[fid]["issue_url"] == url
            assert by_id[fid]["issue_number"] == "7515"

    def test_batch_link_derives_url_from_target_repo_and_number(self):
        self.fids.append(_insert_feedback(
            repo_key="gitcode:source/repo", skill_name="analysis-plan"))
        want = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7516")
        r = client.post("/api/feedback/link-issue", json={
            "feedback_ids": self.fids,
            "issue_number": "7516",
            "issue_repo_key": "gitcode:grape-dev/grape",
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        assert r.json().get("success") is True
        _, stored_url, stored_num = _row(self.fids[0])
        assert stored_url == want and stored_num == "7516"

    def test_batch_link_backfills_row_with_same_number_and_empty_url(self):
        fid = _insert_feedback(
            repo_key="gitcode:source/repo", skill_name="analysis-plan",
            issue_url="", issue_number="7515")
        self.fids.append(fid)
        target = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7515")
        r = client.post("/api/feedback/link-issue", json={
            "feedback_ids": [fid], "issue_url": target,
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is True and body.get("updated") == 1
        _, stored_url, stored_num = _row(fid)
        assert stored_url == target and stored_num == "7515"

    def test_batch_link_rejects_conflicting_existing_link(self):
        fid = _insert_feedback(
            repo_key="gitcode:source/repo", skill_name="analysis-plan",
            issue_url="https://gitcode.com/source/repo/issues/1", issue_number="1")
        self.fids.append(fid)
        target = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7515")
        r = client.post("/api/feedback/link-issue", json={
            "feedback_ids": [fid], "issue_url": target,
        }, headers=self.hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is False
        assert body.get("code") == "ISSUE_LINK_CONFLICT"
        assert body.get("conflicts") == [fid]
        _, stored_url, stored_num = _row(fid)
        assert stored_url.endswith("/issues/1") and stored_num == "1"


class TestConverterNewAndExistingLinks:
    def setup_method(self):
        self.repo = "gitcode:o/r"
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def _insert(self, **kw):
        kw.setdefault("repo_key", self.repo)
        fid = _insert_feedback(**kw)
        self.fids.append(fid)
        return fid

    def test_new_issue_group_writes_same_source_url_and_number(self):
        task_id = f"t-{uuid.uuid4().hex[:6]}"
        title = f"skill-self-{uuid.uuid4().hex[:6]}"
        f1 = self._insert(task_id=task_id, title=title, skill_name="sk",
                          skill_scope="repo", skill_id=1)
        f2 = self._insert(task_id=task_id, title=title, skill_name="sk",
                          skill_scope="repo", skill_id=1)
        url = mgmt_public.repo_issue_url(self.repo, "321")
        with mock.patch.object(conv, "_create_provider_issue",
                               return_value={"number": 321, "url": url}) as m, \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target",
                               return_value=("gitcode", "o", "r")), \
             mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
            conv.convert_pending_feedback(limit=20)
        assert m.called
        for fid in (f1, f2):
            _, stored_url, stored_num = _row(fid)
            assert stored_url == url and stored_num == "321"
            assert stored_url.endswith("/issues/" + stored_num)

    def test_reused_existing_issue_link_matches_number(self):
        title = f"reuse-{uuid.uuid4().hex[:6]}"
        f1 = self._insert(task_id=f"t-{uuid.uuid4().hex[:6]}", title=title,
                          skill_name="sk", skill_scope="repo", skill_id=1)
        with mock.patch.object(conv, "_create_provider_issue") as m, \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target",
                               return_value=("gitcode", "o", "r")), \
             mock.patch.object(conv, "_find_existing_open_issue", return_value=55):
            conv.convert_pending_feedback(limit=20)
        assert not m.called
        _, stored_url, stored_num = _row(f1)
        assert stored_num == "55"
        assert stored_url == conv._issue_url("gitcode", "o", "r", 55)
        assert stored_url.endswith("/issues/55")

    def test_inconsistent_created_link_is_not_written(self):
        fid = self._insert(task_id=f"t-{uuid.uuid4().hex[:6]}",
                           title=f"bad-link-{uuid.uuid4().hex[:6]}",
                           skill_name="sk", skill_scope="repo", skill_id=1)
        with mock.patch.object(conv, "_create_provider_issue",
                               return_value={"number": 321,
                                             "url": "https://gitcode.com/o/r/pulls/321"}), \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target",
                               return_value=("gitcode", "o", "r")), \
             mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
            conv.convert_pending_feedback(limit=20)
        _, stored_url, stored_num = _row(fid)
        assert stored_url == "" and (stored_num or "") == ""


class TestHistoricalBackfill:
    def setup_method(self):
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def test_explicit_mapping_backfills_and_dry_run_does_not_write(self):
        f1 = _insert_feedback(repo_key="gitcode:VodTeam/VOD-Project",
                              issue_number="7515", skill_name="analysis-plan")
        f2 = _insert_feedback(repo_key="gitcode:VodTeam/VOD-Project",
                              issue_number="7515", skill_name="analysis-persist")
        f3 = _insert_feedback(repo_key="gitcode:other/repo",
                              issue_number="7001", skill_name="sk")
        self.fids.extend([f1, f2, f3])
        want7515 = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7515")
        want7001 = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7001")
        plan = plan_feedback_issue_url_backfill(
            issue_repo_map={"7515": "gitcode:grape-dev/grape"},
            feedback_map={str(f3): "gitcode:grape-dev/grape#7001"})
        by_id = {it["id"]: it for it in plan["items"]}
        assert by_id[f1]["issue_url"] == want7515
        assert by_id[f2]["issue_url"] == want7515
        assert by_id[f3]["issue_url"] == want7001
        # dry-run 不写库
        for fid in (f1, f2, f3):
            assert _row(fid)[1] == ""
        mine = [it for it in plan["items"] if it["id"] in (f1, f2, f3)]
        updated = apply_feedback_issue_url_backfill(mine)
        assert updated == 3
        for fid, want, num in ((f1, want7515, "7515"), (f2, want7515, "7515"),
                               (f3, want7001, "7001")):
            _, stored_url, stored_num = _row(fid)
            assert stored_url == want and stored_num == num

    def test_unmapped_rows_are_not_guessed(self):
        fid = _insert_feedback(repo_key="gitcode:VodTeam/VOD-Project",
                               issue_number="8899", skill_name="analysis-plan")
        self.fids.append(fid)
        plan = plan_feedback_issue_url_backfill(issue_repo_map={}, feedback_map={})
        assert fid in {u["id"] for u in plan["unmapped"]}
        assert fid not in {it["id"] for it in plan["items"]}

    def test_feedback_map_backfills_row_without_issue_number(self):
        fid = _insert_feedback(repo_key="gitcode:VodTeam/VOD-Project",
                               issue_number="", skill_name="analysis-plan")
        self.fids.append(fid)
        want = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", "7517")
        plan = plan_feedback_issue_url_backfill(
            issue_repo_map={}, feedback_map={str(fid): "gitcode:grape-dev/grape#7517"})
        by_id = {it["id"]: it for it in plan["items"]}
        assert by_id[fid]["issue_url"] == want
        assert _row(fid)[1] == ""
        updated = apply_feedback_issue_url_backfill([by_id[fid]])
        assert updated == 1
        _, stored_url, stored_num = _row(fid)
        assert stored_url == want and stored_num == "7517"

    def test_script_apply_writes_backup_and_rollback_restores(self):
        import subprocess
        import sys
        import tempfile
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        script = os.path.join(repo_root, "scripts", "backfill_feedback_issue_url.py")
        db_path = os.environ["DEVOPS_DB_PATH"]
        if not os.path.isabs(db_path):
            db_path = os.path.abspath(db_path)
        env = dict(os.environ, DEVOPS_DB_PATH=db_path, DEVOPS_DB_BACKEND="sqlite")
        issue_no = "9752700"
        fid = _insert_feedback(repo_key="gitcode:VodTeam/VOD-Project",
                               issue_number=issue_no, skill_name="analysis-plan")
        self.fids.append(fid)
        backup = os.path.join(tempfile.mkdtemp(), "backup.json")
        spec = f"{issue_no}=gitcode:grape-dev/grape"
        dry = subprocess.run([sys.executable, script, "--issue-repo", spec],
                             cwd=repo_root, env=env, capture_output=True,
                             text=True, timeout=120)
        assert dry.returncode == 0, dry.stderr
        assert _row(fid)[1] == ""
        run = subprocess.run(
            [sys.executable, script, "--issue-repo", spec, "--apply",
             "--backup-file", backup],
            cwd=repo_root, env=env, capture_output=True, text=True, timeout=120)
        assert run.returncode == 0, run.stderr
        assert os.path.exists(backup)
        want = mgmt_public.repo_issue_url("gitcode:grape-dev/grape", issue_no)
        reset_db_connection()
        _, stored_url, stored_num = _row(fid)
        assert stored_url == want and stored_num == issue_no
        rb = subprocess.run([sys.executable, script, "--rollback", backup],
                            cwd=repo_root, env=env, capture_output=True,
                            text=True, timeout=120)
        assert rb.returncode == 0, rb.stderr
        reset_db_connection()
        _, restored_url, restored_num = _row(fid)
        assert restored_url == "" and restored_num == issue_no
