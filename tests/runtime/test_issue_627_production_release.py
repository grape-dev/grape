
import os

import sys

import time

import uuid

from datetime import datetime, timedelta, timezone

from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

REPO_KEY = "gitcode:issue627-org/repo"

OWNER = "issue627-org"

REPO = "repo"

_uid = None

_headers = {}

_OTHER_HEADERS = {}

_SHA = "a" * 40

_SHA2 = "b" * 40

_ENV = "prod-shanghai"

_EVIDENCE = "sre-验收报告#77"

DEFAULT_TTL = 24 * 3600

_MOCK_ISSUE_SEQ = [9000]

_post_mock = None

_patcher = None

def _jwt(user):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user["id"], user["username"], get_token_version(user["id"]))

def _fake_post_gitcode_issue(self, title, body="", assignee=""):
    _MOCK_ISSUE_SEQ[0] += 1
    return {"number": _MOCK_ISSUE_SEQ[0], "title": title,
            "body": body or "", "html_url": "issues/" + str(_MOCK_ISSUE_SEQ[0])}

def setup_module():
    global _uid, _headers, _OTHER_HEADERS, _patcher, _post_mock
    from src.api.db_setup import init_database
    init_database()
    _clean()
    _uname = f"issue627_user_{uuid.uuid4().hex[:6]}"
    _other = f"issue627_other_{uuid.uuid4().hex[:6]}"
    _uid = (grape_account_db.create_grape_account(_uname, email=None, password="pw123")
            or grape_account_db.get_grape_account_by_username(_uname))
    _other_acc = (grape_account_db.create_grape_account(_other, email=None, password="pw123")
                  or grape_account_db.get_grape_account_by_username(_other))
    _headers = {"Authorization": f"Bearer {_jwt(_uid)}"}
    _OTHER_HEADERS = {"Authorization": f"Bearer {_jwt(_other_acc)}"}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)",
            (_uid["id"], REPO_KEY, OWNER, REPO))
        db.commit()
    _patcher = mock.patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
                          side_effect=_fake_post_gitcode_issue)
    _post_mock = _patcher.start()

def teardown_module():
    global _patcher, _post_mock
    if _patcher:
        _patcher.stop()
        _patcher = None
        _post_mock = None
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()

def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("issue", "issue_state", "events", "agent_tasks", "production_release"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()

def _seed_issue(status="completed", stage="done", number=77):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, "
            "completed_reason, completed_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
            (_uid["id"], "issue627_tester", REPO_KEY, number, f"Task #{number}", status,
             "user_confirmed"))
        tid = c.lastrowid
        db.commit()
    if stage:
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO_KEY, f"#{number}", stage, "user")
    return tid

def _seed_sre_event(number=77, sha=_SHA, status="completed"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"Task #{number}",
        issue_id=f"#{number}", source="a2a", agent_type="sre", actor="sre",
        summary="SRE 验收完成", status=status,
        payload={"issue_number": number, "candidate_sha": sha, "evidence": _EVIDENCE,
                 "context": "sre 验收完成"},
    )

def _body(sha=_SHA, env=_ENV, evidence=_EVIDENCE, approved_at=None):
    return {
        "candidate_sha": sha,
        "target_env": env,
        "evidence_ref": evidence,
        "approved_at": approved_at or datetime.now(timezone.utc).isoformat(),
    }

def _post_create(issue_card_id, body=None, headers=None):
    if headers is None:
        headers = _headers
    return client.post(f"/api/issues/{issue_card_id}/production-release",
                       json=body or _body(), headers=headers)

def _subissue_count(number):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM issue WHERE repo_key=? AND parent_issue_number=? "
                  "AND release_target_env != ''",
                  (REPO_KEY, number))
        return c.fetchone()[0]

def _get_subissue_row(number):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, issue_number, parent_issue_number, is_subtask_mode, "
            "release_candidate_sha, release_target_env, release_evidence_ref, "
            "release_result, release_failure_reason, release_approved_by, release_approved_at, "
            "status, stage, completed_reason "
            "FROM issue WHERE repo_key=? AND parent_issue_number=? AND release_target_env != '' "
            "ORDER BY id DESC LIMIT 1", (REPO_KEY, number))
        return c.fetchone()

def _get_issue_row(number):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, completed_reason, completed_at, title FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (REPO_KEY, number))
        return c.fetchone()

def _get_events_count():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO_KEY,))
        return c.fetchone()[0]

def _latest_sre_a2a_event(number):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
            "AND agent_type='sre' AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
            (REPO_KEY, f"#{number}"))
        return c.fetchone()

class TestCreateRejects:
    def test_reject_non_terminal_issue(self):
        _clean()
        tid = _seed_issue(status="active", stage="sre", number=101)
        r = _post_create(tid)
        assert r.status_code == 400, r.text
        assert "not_terminal" in r.text or "终态" in r.text

    def test_reject_no_sre_acceptance(self):
        _clean()
        tid = _seed_issue(status="completed", number=102)
        r = _post_create(tid)
        assert r.status_code == 400, r.text
        assert "no_sre_acceptance" in r.text or "验收" in r.text

    def test_reject_candidate_mismatch(self):
        _clean()
        tid = _seed_issue(status="completed", number=103)
        _seed_sre_event(number=103, sha=_SHA)
        r = _post_create(tid, _body(sha=_SHA2))
        assert r.status_code == 400, r.text
        assert "candidate_mismatch" in r.text or "候选" in r.text

    def test_reject_approval_expired(self):
        _clean()
        tid = _seed_issue(status="completed", number=104)
        _seed_sre_event(number=104, sha=_SHA)
        _old = (datetime.now(timezone.utc) - timedelta(seconds=DEFAULT_TTL + 3600)).isoformat()
        r = _post_create(tid, _body(approved_at=_old))
        assert r.status_code == 400, r.text
        assert "approval_expired" in r.text or "过期" in r.text

    def test_reject_invalid_target_env(self):
        _clean()
        tid = _seed_issue(status="completed", number=105)
        _seed_sre_event(number=105, sha=_SHA)
        r = _post_create(tid, _body(env=""))
        assert r.status_code == 400, r.text
        assert "invalid_target" in r.text or "目标" in r.text

    def test_reject_unauthorized_caller(self):
        _clean()
        tid = _seed_issue(status="completed", number=106)
        _seed_sre_event(number=106, sha=_SHA)
        r = _post_create(tid, headers={})
        assert r.status_code in (401, 403), r.text
        assert _subissue_count(106) == 0, "未授权调用不得创建发布子单"

    def test_reject_session_token(self):
        _clean()
        tid = _seed_issue(status="completed", number=107)
        _seed_sre_event(number=107, sha=_SHA)
        r = _post_create(tid, headers={"Authorization": "Bearer tk_fake_session_token"})
        assert r.status_code in (401, 403), r.text
        assert _subissue_count(107) == 0, "会话 token 通道不得创建发布子单"

    def test_reject_invalid_sha_format(self):
        _clean()
        tid = _seed_issue(status="completed", number=108)
        _seed_sre_event(number=108, sha=_SHA)
        r = _post_create(tid, _body(sha="shortsha"))
        assert r.status_code == 400, r.text

    def test_rejects_leave_evidence_untouched(self):
        _clean()
        tid = _seed_issue(status="completed", number=109)
        _seed_sre_event(number=109, sha=_SHA)
        _before_issue = _get_issue_row(109)
        _before_events = _get_events_count()
        _mocked_calls = _post_mock.call_count
        r = _post_create(tid, _body(sha=_SHA2))
        assert r.status_code == 400
        assert _get_issue_row(109) == _before_issue, "拒绝路径不得改动 issue 行"
        assert _get_events_count() == _before_events, "拒绝路径不得增删验收事件"
        assert _subissue_count(109) == 0, "拒绝路径不得创建发布子单"
        assert _post_mock.call_count == _mocked_calls, "拒绝路径不得调用平台建单"

class TestCreateSuccess:
    def test_create_binds_all_elements(self):
        _clean()
        tid = _seed_issue(status="completed", number=120)
        _seed_sre_event(number=120, sha=_SHA)
        r = _post_create(tid)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data.get("ok") is True
        assert data.get("sub_issue_number")
        sub_num = data["sub_issue_number"]
        row = _get_subissue_row(120)
        assert row, "发布子单 issue 行应存在"
        (_id, _num, _parent, _subtask, _sha, _env, _evid, _res, _reason,
         _ap, _at, _status, _stage, _creason) = row
        assert _num == sub_num
        assert _parent == 120
        assert _subtask == 1, "发布子单必须 is_subtask_mode=1（复用子任务机制）"
        assert _sha == _SHA and _env == _ENV
        assert _evid == _EVIDENCE
        assert _ap == _uid["id"] and _at, "批准来源（用户身份+时间）必须落库"
        assert _status == "processing", f"子单应处于 processing，实际 {_status}"
        assert _stage == "sre", f"子单应直通 sre，实际 {_stage}"
        assert _res in ("", None), f"未回填前 release_result 应为空，实际 {_res}"

    def test_create_dispatches_sre_a2a_event(self):
        _clean()
        tid = _seed_issue(status="completed", number=121)
        _seed_sre_event(number=121, sha=_SHA)
        r = _post_create(tid)
        assert r.status_code == 200, r.text
        sub_num = r.json().get("sub_issue_number")
        row = _latest_sre_a2a_event(sub_num)
        assert row, "应创建 sre a2a_event（子单 issue 时间线）"
        _seq, _payload = row
        import json as _j
        _p = _j.loads(_payload or "{}")
        assert int(_p.get("issue_number") or 0) == sub_num
        assert _p.get("parent_issue") == "#121"
        assert _p.get("is_subtask_mode") in (True, 1)
        assert "production_release" not in _p, "旁路 production_release 锚点应已移除"
        _ctx = _p.get("context", "")
        assert _SHA[:12] in _ctx and _ENV in _ctx, "发布上下文应携带候选SHA/目标环境"

    def test_duplicate_submission_rejected(self):
        _clean()
        tid = _seed_issue(status="completed", number=122)
        _seed_sre_event(number=122, sha=_SHA)
        r1 = _post_create(tid)
        assert r1.status_code == 200, r1.text
        r2 = _post_create(tid)
        assert r2.status_code == 409, r2.text
        assert "duplicate" in r2.text or "重复" in r2.text
        assert _subissue_count(122) == 1, "重复提交不得新建子单"

    def test_query_endpoint_returns_status_and_bindings(self):
        _clean()
        tid = _seed_issue(status="completed", number=123)
        _seed_sre_event(number=123, sha=_SHA)
        _post_create(tid)
        r = client.get(f"/api/issues/{tid}/production-release", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        items = data.get("releases") if isinstance(data, dict) else data
        assert items and len(items) >= 1
        _it = items[0]
        assert _it.get("candidate_sha") == _SHA
        assert _it.get("target_env") == _ENV
        assert _it.get("parent_issue_number") == 123
        assert "status" in _it and "result" in _it and "failure_reason" in _it

class TestResultBranches:
    def test_fill_deployed_success(self):
        from src.domains.runtime.issues_center import create_release_subissue, _backfill_release_subissue_result
        _clean()
        tid = _seed_issue(status="completed", number=130)
        _seed_sre_event(number=130, sha=_SHA)
        out = _create_direct(130)
        assert out
        sub_num, seq = out
        _backfill_release_subissue_result(
            repo_key=REPO_KEY, issue_number=sub_num, exit_code=0,
            result_text='{"artifacts": ["deploy_url: https://prod.example.com/app"]}')
        row = _get_subissue_row(130)
        assert row[7] == "deployed_success", row
        assert row[8] == ""
        assert row[11] == "completed", "子单终态 status=completed"
        assert row[12] == "done", "子单终态 stage=done"

    def test_fill_deploy_failed(self):
        from src.domains.runtime.issues_center import _backfill_release_subissue_result
        _clean()
        tid = _seed_issue(status="completed", number=131)
        _seed_sre_event(number=131, sha=_SHA)
        out = _create_direct(131)
        sub_num, seq = out
        _backfill_release_subissue_result(
            repo_key=REPO_KEY, issue_number=sub_num, exit_code=1,
            result_text="部署失败：目标主机不可达")
        row = _get_subissue_row(131)
        assert row[7] == "deploy_failed"
        assert row[8] and "不可达" in row[8], "失败原因应可查询"

    def test_fill_not_executed(self):
        from src.domains.runtime.issues_center import _backfill_release_subissue_result
        _clean()
        tid = _seed_issue(status="completed", number=132)
        _seed_sre_event(number=132, sha=_SHA)
        out = _create_direct(132)
        sub_num, seq = out
        _backfill_release_subissue_result(
            repo_key=REPO_KEY, issue_number=sub_num, exit_code=0,
            result_text="任务结束但未执行部署")
        row = _get_subissue_row(132)
        assert row[7] == "not_executed"

    def test_completed_stage_is_not_release_success(self):
        from src.domains.runtime.issues_center import _backfill_release_subissue_result
        _clean()
        tid = _seed_issue(status="completed", number=133)
        _seed_sre_event(number=133, sha=_SHA)
        out = _create_direct(133)
        sub_num, seq = out
        _backfill_release_subissue_result(
            repo_key=REPO_KEY, issue_number=sub_num, exit_code=0, result_text="noop")
        assert _get_issue_row(133)[0] == "completed", "源需求终态不变"
        assert _get_subissue_row(133)[7] == "not_executed", "发布结果独立判定"

def _create_direct(number, sha=_SHA):
    from src.domains.runtime.issues_center import create_release_subissue
    out = create_release_subissue(
        repo_key=REPO_KEY, issue_number=number, candidate_sha=sha,
        target_env=_ENV, evidence_ref=_EVIDENCE,
        approved_by=_uid["id"],
        approved_at=datetime.now(timezone.utc).isoformat(),
        api_token="test_tok", dispatch=False)
    return (out.get("sub_issue_number"), out.get("seq"))

class TestBackfillIntegration:

    def _mk_sre_task_for_subissue(self, sub_num):
        import json as _json
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.engine.service import enqueue_task
        _seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title=f"Sub #{sub_num}",
            issue_id=f"#{sub_num}", source="a2a", agent_type="sre", actor="",
            summary="生产发布", status="running",
            payload={"repository": f"{OWNER}/{REPO}", "issue_number": sub_num,
                     "context": f"发布子单 #{sub_num} 生产部署", "parent_issue": "#150"})
        _task_id = enqueue_task(
            agent_session_id="sess-issue627", runtime_id=0, event_seq=_seq, pool_agent_type="sre",
            issue_id=f"#{sub_num}", repo_key=REPO_KEY, agent_type="sre", skill="cloud-deploy",
            prompt="p", cwd="/tmp", runtime_session_id="", issue_session_id="",
            event_type="a2a_event", account="", user_id=0, repo_gitcode_token="",
            env_extra={}, skill_path="", skill_id=0, pool_tag="",
            pool_engine_ids="")
        return _task_id, _seq

    def test_complete_task_backfills_deployed_success(self):
        from src.domains.runtime.engine.service import complete_task
        _clean()
        _seed_issue(status="completed", number=150)
        _seed_sre_event(number=150, sha=_SHA)
        out = _create_direct(150)
        sub_num = out[0]
        task_id, seq = self._mk_sre_task_for_subissue(sub_num)
        complete_task(task_id, '{"artifacts": ["deploy_url: https://prod.example.com/x"]}',
                      exit_code=0)
        row = _get_subissue_row(150)
        assert row[7] == "deployed_success", row
        assert row[11] == "completed", "子单终态 status=completed"
        assert row[13] == "release_deployed_success", row

    def test_complete_task_backfills_deploy_failed(self):
        from src.domains.runtime.engine.service import complete_task
        _clean()
        _seed_issue(status="completed", number=151)
        _seed_sre_event(number=151, sha=_SHA)
        out = _create_direct(151)
        sub_num = out[0]
        task_id, seq = self._mk_sre_task_for_subissue(sub_num)
        complete_task(task_id, "部署失败：镜像拉取超时", exit_code=1)
        row = _get_subissue_row(151)
        assert row[7] == "deploy_failed"
        assert "镜像" in row[8]
        assert row[13] == "release_deploy_failed", row

    def test_complete_task_backfills_not_executed(self):
        from src.domains.runtime.engine.service import complete_task
        _clean()
        _seed_issue(status="completed", number=152)
        _seed_sre_event(number=152, sha=_SHA)
        out = _create_direct(152)
        sub_num = out[0]
        task_id, seq = self._mk_sre_task_for_subissue(sub_num)
        complete_task(task_id, "noop", exit_code=0)
        row = _get_subissue_row(152)
        assert row[7] == "not_executed"

    def test_normal_sre_task_unaffected(self):
        from src.domains.runtime.engine.service import complete_task
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.engine.service import enqueue_task
        _clean()
        _seed_issue(status="completed", number=153)
        _seed_sre_event(number=153, sha=_SHA)
        _seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="t", issue_id="#153",
            source="a2a", agent_type="sre", actor="", summary="普通 sre", status="running",
            payload={"repository": f"{OWNER}/{REPO}", "issue_number": 153})
        task_id = enqueue_task(
            agent_session_id="sess-issue627b", runtime_id=0, event_seq=_seq, pool_agent_type="sre",
            issue_id="#153", repo_key=REPO_KEY, agent_type="sre", skill="cloud-deploy",
            prompt="p", cwd="/tmp", runtime_session_id="", issue_session_id="",
            event_type="a2a_event", account="", user_id=0, repo_gitcode_token="",
            env_extra={}, skill_path="", skill_id=0, pool_tag="",
            pool_engine_ids="")
        complete_task(task_id, '{"artifacts": ["deploy_url: https://x.example.com"]}',
                      exit_code=0)
        assert _subissue_count(153) == 0, "普通 sre 任务不得产生发布子单回填"

class TestStateMachineIntact:
    def test_task_status_flows_completed_single_revert_exit(self):
        from src.domains.runtime.issues_center import _TASK_STATUS_FLOWS
        assert _TASK_STATUS_FLOWS.get("completed") == ("pending_review",)
        assert "completed" in _TASK_STATUS_FLOWS

    def test_stage_to_task_status_untouched(self):
        import src.api.session_store as ss
        import inspect
        src_text = inspect.getsource(ss.set_issue_stage)
        assert "'done': 'completed'" in src_text or "\"done\": \"completed\"" in src_text

    def test_production_release_table_removed(self):
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='production_release'").fetchone()
        assert row is None, "旁路 production_release 表应已移除"

class TestReviewFixesPR799:

    def test_r1_case_variant_duplicate_rejected(self):
        _clean()
        tid = _seed_issue(status="completed", number=160)
        _seed_sre_event(number=160, sha=_SHA)
        r1 = _post_create(tid, body=_body(sha=_SHA))
        assert r1.status_code == 200, r1.text
        r2 = _post_create(tid, body=_body(sha=_SHA.upper()))
        assert r2.status_code == 409, f"大小写变体应命中唯一性拒绝，实际 {r2.status_code}: {r2.text}"
        assert _subissue_count(160) == 1, "大小写变体不得新建子单"

    def test_r1_sha_normalized_to_lower_on_store(self):
        _clean()
        tid = _seed_issue(status="completed", number=161)
        _seed_sre_event(number=161, sha=_SHA)
        r = _post_create(tid, body=_body(sha=_SHA.upper()))
        assert r.status_code == 200, r.text
        row = _get_subissue_row(161)
        assert row[4] == _SHA, f"落库 SHA 应统一为小写，实际 {row[4]}"
        assert r.json().get("candidate_sha") == _SHA

    def test_r2_fail_task_backfills_deploy_failed(self):
        from src.domains.runtime.engine.service import fail_task
        _clean()
        _seed_issue(status="completed", number=162)
        _seed_sre_event(number=162, sha=_SHA)
        out = _create_direct(162)
        sub_num = out[0]
        task_id, seq = self._mk_sre_task_for_subissue(sub_num)
        fail_task(task_id, "部署失败：目标主机不可达", exit_code=1)
        row = _get_subissue_row(162)
        assert row[7] == "deploy_failed", f"fail_task 终态后子单必须回填结果，实际 {row[7]}"
        assert row[8] and "不可达" in row[8], "失败原因应可查询"

    def test_r2_fail_task_backfills_then_complete_no_override(self):
        from src.domains.runtime.engine.service import fail_task, complete_task
        _clean()
        _seed_issue(status="completed", number=163)
        _seed_sre_event(number=163, sha=_SHA)
        out = _create_direct(163)
        sub_num = out[0]
        task_id, seq = self._mk_sre_task_for_subissue(sub_num)
        fail_task(task_id, "部署失败：节点掉电", exit_code=1)
        complete_task(task_id, '{"artifacts": ["deploy_url: https://x.example.com"]}', exit_code=0)
        row = _get_subissue_row(163)
        assert row[7] == "deploy_failed", "已完成回填的失败结果不得被迟到上报覆盖"

    def test_r2_fail_task_normal_sre_unaffected(self):
        from src.domains.runtime.engine.service import fail_task
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.engine.service import enqueue_task
        _clean()
        _seed_issue(status="completed", number=164)
        _seed_sre_event(number=164, sha=_SHA)
        _seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="t", issue_id="#164",
            source="a2a", agent_type="sre", actor="", summary="普通 sre", status="running",
            payload={"repository": f"{OWNER}/{REPO}", "issue_number": 164})
        task_id = enqueue_task(
            agent_session_id="sess-issue627c", runtime_id=0, event_seq=_seq, pool_agent_type="sre",
            issue_id="#164", repo_key=REPO_KEY, agent_type="sre", skill="cloud-deploy",
            prompt="p", cwd="/tmp", runtime_session_id="", issue_session_id="",
            event_type="a2a_event", account="", user_id=0, repo_gitcode_token="",
            env_extra={}, skill_path="", skill_id=0, pool_tag="", pool_engine_ids="")
        fail_task(task_id, "worker 崩溃", exit_code=1)
        assert _subissue_count(164) == 0, "普通 sre 任务失败不得产生发布子单回填"

    def test_r3_evidence_ref_length_capped(self):
        _clean()
        tid = _seed_issue(status="completed", number=165)
        _seed_sre_event(number=165, sha=_SHA)
        r = _post_create(tid, body=_body(evidence="x" * 600))
        assert r.status_code >= 400, f"超长 evidence_ref 应被拒绝，实际 {r.status_code}"
        assert _subissue_count(165) == 0, "拒绝路径零写入"

    def test_r4_create_endpoint_is_sync(self):
        import inspect
        from src.domains.runtime.routes.issues import create_production_release_endpoint
        assert not inspect.iscoroutinefunction(create_production_release_endpoint), \
            "创建端点应改为同步 def，避免 ThreadPoolExecutor+asyncio.run 阻塞事件循环"

    def _mk_sre_task_for_subissue(self, sub_num):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.engine.service import enqueue_task
        _seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title=f"Sub #{sub_num}",
            issue_id=f"#{sub_num}", source="a2a", agent_type="sre", actor="",
            summary="生产发布", status="running",
            payload={"repository": f"{OWNER}/{REPO}", "issue_number": sub_num,
                     "context": f"发布子单 #{sub_num} 生产部署", "parent_issue": "#162"})
        _task_id = enqueue_task(
            agent_session_id=f"sess-issue627-r{sub_num}", runtime_id=0, event_seq=_seq,
            pool_agent_type="sre", issue_id=f"#{sub_num}", repo_key=REPO_KEY,
            agent_type="sre", skill="cloud-deploy", prompt="p", cwd="/tmp",
            runtime_session_id="", issue_session_id="", event_type="a2a_event",
            account="", user_id=0, repo_gitcode_token="", env_extra={}, skill_path="",
            skill_id=0, pool_tag="", pool_engine_ids="")
        return _task_id, _seq

class TestReviewFixesPR818:

    def test_unique_index_exists_and_blocks_duplicate_rows(self):
        import sqlite3 as _sq
        with db_lock:
            c = db.cursor()
            _idx = c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_release_subissue'"
            ).fetchone()
        assert _idx, "部分唯一索引 uq_release_subissue 应已创建（DB 唯一性兜底）"
        _clean()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "parent_issue_number, release_candidate_sha, release_target_env) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_uid["id"], "t", REPO_KEY, 9101, "sub1", 180, _SHA, _ENV))
            db.commit()
            try:
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                    "parent_issue_number, release_candidate_sha, release_target_env) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (_uid["id"], "t", REPO_KEY, 9102, "sub2", 180, _SHA, _ENV))
                db.commit()
                raised = False
            except Exception as _ie:
                db.rollback()
                raised = "unique" in str(_ie).lower()
        assert raised, "同（repo+parent+sha+env）第二行应被唯一索引拒绝"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "parent_issue_number, release_candidate_sha, release_target_env) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_uid["id"], "t", REPO_KEY, 9103, "normal", 180, _SHA, ""))
            db.commit()

    def test_race_unique_violation_maps_to_409(self):
        import sqlite3 as _sq
        from src.domains.runtime.issues_center import create_release_subissue, ProductionReleaseError
        _clean()
        _seed_issue(status="completed", number=181)
        _seed_sre_event(number=181, sha=_SHA)
        with mock.patch("src.domains.runtime.issues_center._sync_release_fields",
                        side_effect=_sq.IntegrityError(
                            "UNIQUE constraint failed: issue.repo_key, issue.parent_issue_number")):
            try:
                create_release_subissue(
                    repo_key=REPO_KEY, issue_number=181, candidate_sha=_SHA,
                    target_env=_ENV, evidence_ref=_EVIDENCE, approved_by=_uid["id"],
                    approved_at=datetime.now(timezone.utc).isoformat(),
                    api_token="t", dispatch=False)
                raised = None
            except ProductionReleaseError as _pe:
                raised = _pe
        assert raised is not None, "唯一冲突应抛 ProductionReleaseError 而非静默 200"
        assert getattr(raised, "status", None) == 409, \
            f"唯一约束冲突应映射 409，实际 {getattr(raised, 'status', None)}"
        assert raised.code == "duplicate"

    def test_bind_failure_raises_archive_failed(self):
        from src.domains.runtime.issues_center import create_release_subissue, ProductionReleaseError
        _clean()
        _seed_issue(status="completed", number=182)
        _seed_sre_event(number=182, sha=_SHA)
        with mock.patch("src.domains.runtime.issues_center._sync_release_fields",
                        side_effect=RuntimeError("db locked")):
            try:
                create_release_subissue(
                    repo_key=REPO_KEY, issue_number=182, candidate_sha=_SHA,
                    target_env=_ENV, evidence_ref=_EVIDENCE, approved_by=_uid["id"],
                    approved_at=datetime.now(timezone.utc).isoformat(),
                    api_token="t", dispatch=False)
                raised = None
            except ProductionReleaseError as _pe:
                raised = _pe
        assert raised is not None, "绑定失败应显式抛错（R2 部分失败不得静默）"
        assert getattr(raised, "status", None) == 500
        assert raised.code == "release_archive_failed"

    def test_stage_failure_raises_archive_failed(self):
        from src.domains.runtime.issues_center import create_release_subissue, ProductionReleaseError
        _clean()
        _seed_issue(status="completed", number=183)
        _seed_sre_event(number=183, sha=_SHA)
        with mock.patch("src.api.session_store.set_issue_stage",
                        side_effect=RuntimeError("stage write failed")):
            try:
                create_release_subissue(
                    repo_key=REPO_KEY, issue_number=183, candidate_sha=_SHA,
                    target_env=_ENV, evidence_ref=_EVIDENCE, approved_by=_uid["id"],
                    approved_at=datetime.now(timezone.utc).isoformat(),
                    api_token="t", dispatch=False)
                raised = None
            except ProductionReleaseError as _pe:
                raised = _pe
        assert raised is not None, "置阶段失败应显式抛错（R2 部分失败不得静默）"
        assert getattr(raised, "status", None) == 500
        assert raised.code == "release_archive_failed"

    def test_is_release_subissue_accepts_hash_prefixed_id(self):
        from src.domains.runtime.issues_center import is_release_subissue
        _clean()
        tid = _seed_issue(status="completed", number=184)
        _seed_sre_event(number=184, sha=_SHA)
        r = _post_create(tid)
        assert r.status_code == 200, r.text
        sub_num = r.json()["sub_issue_number"]
        assert is_release_subissue(REPO_KEY, f"#{sub_num}") is True
        assert is_release_subissue(REPO_KEY, sub_num) is True
        assert is_release_subissue(REPO_KEY, "#184") is False, "源需求（非子单）应为 False"

    def test_is_release_subissue_title_prefix_fallback(self):
        from src.domains.runtime.issues_center import is_release_subissue
        _clean()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title) "
                "VALUES (?,?,?,?,?)",
                (_uid["id"], "t", REPO_KEY, 9201,
                 "发布子单：需求 #185 → prod-shanghai @ aaaaaaaaaaaa"))
            db.commit()
        assert is_release_subissue(REPO_KEY, "#9201") is True, \
            "绑定要素落库前（竞态窗口）应按标题前缀兜底识别"
        _seed_issue(status="active", stage="vod", number=9202)
        assert is_release_subissue(REPO_KEY, "#9202") is False, "普通 issue 不得误判"

    def test_legacy_production_release_table_dropped(self):
        with db_lock:
            c = db.cursor()
            c.execute("CREATE TABLE IF NOT EXISTS production_release (id INTEGER PRIMARY KEY)")
            c.execute(
                "DELETE FROM grape_t_schema_migrations WHERE version='202611020004'")
            db.commit()
        from src.api.db_setup import init_database
        init_database()
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='production_release'"
            ).fetchone()
        assert row is None, "迁移应 DROP 遗留 production_release 表"

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth import grape_account_db
