import asyncio
import json
import os
import sqlite3
import sys
import threading

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/flow2c1"
NUM = 9101


@pytest.fixture
def env_c1(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield _conn
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


def _seed_issue_c1(status="processing"):
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status) VALUES (?,?,?,?,?,?,?)",
            (2, "realuser", RK, NUM, "标题", "desc", status))
        c.execute("INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) "
                  "VALUES (?,?,?,?)", (RK, f"#{NUM}", "coding", "coding"))
        _sm.db.commit()


def _skips_c1():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        return [r[0] for r in c.execute(
            "SELECT reason FROM event_skipped WHERE repo_key=?", (RK,)).fetchall()]


def _run_c1(note, *, username="agentuser", cid=90001, extra_oa=None):
    from src.domains.runtime.pipeline import event_pipeline as ep
    payload = {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/flow2c1"},
        "object_attributes": {"noteable_type": "Issue", "noteable_iid": NUM,
                              "note": note, "id": cid},
        "user": {"username": username},
    }
    if extra_oa:
        payload["object_attributes"].update(extra_oa)
    return ep.run_pipeline(json.dumps(payload).encode(),
                           {"X-GitCode-Event": "Note Hook"},
                           account="test/flow2c1", repo_key_override="test/flow2c1")


def _clean_c1():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        for sql in (
                "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/flow2c1%'",
                "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/flow2c1%'",
                "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/flow2c1%'",
                "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/flow2c1%'",
                "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/flow2c1%'",
                "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/flow2c1%'"):
            try:
                c.execute(sql)
            except Exception:
                pass
        _sm.db.commit()


class TestCombo1SelfLoopChain:

    def test_50_agent_self_receipts_filtered_and_deep_chain_terminated(self, env_c1):
        _clean_c1()
        _seed_issue_c1()
        for i in range(50):
            _run_c1(f"[Coding Agent] 回执 #{i} 已完成实现，请审查。",
                    username=f"agentuser{i % 7}", cid=91001 + i)
        reasons = [r.split(":")[0] for r in _skips_c1()]
        assert reasons.count("agent_self_comment_prefix") >= 50, reasons[:10]
        import src.kernel.session_manager as _sm2
        with _sm2.db_lock:
            n_events = _sm2.db.cursor().execute(
                "SELECT COUNT(*) FROM events WHERE repo_key LIKE 'gitcode:test/flow2c1%'").fetchone()[0]
        assert n_events == 0, f"自回执不得建派发事件，实际 {n_events}"

        res = _run_c1("继续处理这条回执", username="realuser", cid=91099,
                      extra_oa={"loop_depth": 3, "parent_comment_id": "91098"})
        assert res.get("skipped") == "comment_loop_exceeded", res
        assert "comment_loop_exceeded" in _skips_c1()

        from src.kernel import event_scope
        from src.kernel import self_loop_guard as slg
        import src.domains.runtime.pipeline.event_pipeline as epl
        assert event_scope.COMMENT_EVENT_TYPES is slg.COMMENT_EVENT_TYPES
        assert event_scope.SELF_LOOP_EVENT_TYPES is slg.SELF_LOOP_EVENT_TYPES
        assert event_scope.LEDGER_EVENT_TYPES == (
            slg.SELF_LOOP_EVENT_TYPES | frozenset(event_scope.OUTBOUND_ISSUE_EVENT_TYPES))
        assert epl._COMMENT_EVENT_TYPES is slg.COMMENT_EVENT_TYPES

    def test_status_change_family_blocked_bypass_not_extended(self, env_c1):
        _clean_c1()
        from src.domains.runtime.pipeline import event_pipeline as epl

        bypass_comment = {
            "repo_key": RK, "event_type": "issue_comment",
            "issue_id": f"#{NUM}", "provider": "gitcode",
            "content_type": "note", "content_id": "91001",
            "reasons": ["self_loop"]}
        bypass = {"repo_key": RK, "event_type": "issue_closed",
                  "issue_id": f"#{NUM}", "provider": "gitcode",
                  "content_type": "issue_close", "content_id": str(NUM),
                  "reasons": ["self_loop"]}
        assert epl._self_loop_clear_bypass_allows(
            {"_self_loop_clear_bypass": bypass_comment}, RK, "issue_comment") is True
        assert epl._should_skip_self_loop("issue_closed", True) is True
        guarded = (epl._should_skip_self_loop("issue_closed", True)
                   and not ("issue_closed" in epl._COMMENT_EVENT_TYPES
                            and epl._self_loop_clear_bypass_allows(
                                {"_self_loop_clear_bypass": bypass}, RK, "issue_closed")))
        assert guarded is True, "状态变更族不得被 bypass 放行"

        import src.kernel.session_manager as _sm
        with _sm.db_lock:
            _sm.db.execute(
                "INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                "VALUES (?,?,?,?,?)", (RK, f"#{NUM}", "issue_closed", "self_loop", ""))
            _sm.db.commit()
        import src.domains.runtime.routes.events as ev
        info = ev._self_loop_block_info({
            "repo_key": RK, "issue_id": f"#{NUM}", "event_type": "issue_closed",
            "payload": {"object_attributes": {"iid": NUM, "number": NUM}}})
        assert info.get("blocked") is True, info
        assert info.get("reason") == "self_loop"


from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestCombo2A2AThreeLayerGuards(A2AGuardTestBase):

    def _purge_issues(self):
        with db_lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM issue WHERE repo_key LIKE 'gitcode:owner/repo%'")
                db.commit()
            except Exception:
                pass

    def setup_method(self):
        self._purge_issues()

    def teardown_method(self):
        self._purge_issues()
        A2AGuardTestBase.teardown_method(self)

    def _body(self, agent="qa", **extra):
        body = {"agent": agent, "payload": {
            "repository": "owner/repo", "account": "owner/repo",
            "issue_number": "5", "pr_number": "564",
            "context": "flow2 combo"}}
        body.update(extra)
        return body

    def _seed_coding_running(self):
        from src.domains.runtime.event_store import append_event
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "pr_number": "564",
                     "_review_head_sha": "708c1760aa11bb22cc33dd44ee55ff6677889900",
                     "context": "coding 修复中"},
            status="running", result="coding 修复中")

    def test_layer1_self_running_dispatch_allowed(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
            "sha": "708c1760aa11bb22cc33dd44ee55ff6677889900",
            "ref": "feat/x", "reason": ""})
        client = self._setup()
        coding_seq = self._seed_coding_running()
        token = self._seed_caller_session(
            coding_seq, agent="coding", session_key="task-flow2-coding")
        resp = client.post("/api/a2a", json=self._body(),
                           headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_review_downstream_coding_active", data
        assert data.get("skipped") != "cross_channel_active", data

    def test_layer2_issue_closed_dispatch_rejected(self):
        from src.kernel.repo_key import A2A_ISSUE_CLOSED
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=5", (REPO_KEY,))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "status, completed_reason) VALUES (0, 'tester', ?, 5, 'lifecycle', "
                "'completed', 'issue_closed')", (REPO_KEY,))
            db.commit()
        client = self._setup()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=5", (REPO_KEY,))
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "status, completed_reason) VALUES (0, 'tester', ?, 5, 'lifecycle', "
                "'completed', 'issue_closed')", (REPO_KEY,))
            db.commit()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["issue_state"] == "closed", data
        assert self._events_for("qa") == [], "关闭 Issue 不得创建新任务"

    def test_layer3_duplicate_dispatch_409_with_suggestions(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.event_store import (
            claim_event_guard, update_event_guard_seq)
        client = self._setup()
        holder_seq = append_event(
            repo_key=REPO_KEY, event_type="issue_updated", title="issue #5 updated",
            issue_id="#5", agent_type="issue", status="running",
            payload={"issue_number": "5", "context": "flow2"})
        assert claim_event_guard(REPO_KEY, "#5", "issue") is True
        update_event_guard_seq(REPO_KEY, "#5", "issue", holder_seq)
        resp = client.post("/api/a2a", json=self._body(agent="issue"))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["skipped"] == "cross_channel_active", data
        assert data["existing_seq"] == holder_seq, data
        assert data["dedup_reason_code"] == "duplicate_active_event", data
        actions = {a.get("action") for a in (data.get("suggested_actions") or [])}
        assert {"queue", "allow_queue", "idempotency_key"} <= actions, actions


class TestCombo3BaselineSentinelAttribution:

    def test_local_sentinel_no_mismatch_and_workspace_attribution(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import repogit
        from src.domains.runtime.agents import failure_info as fi

        monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("哨兵分支不得执行 git 比对")))
        repogit._write_workspace_marker(str(tmp_path), "9102", "coding", baseline="weekly-mys")
        repogit._validate_issue_baseline(
            str(tmp_path), "9102", "coding", "local-flow2", requested="local-flow2",
            repo_key="gitcode:test/flow2c3", strict_override=True)

        msg = ("workspace baseline mismatch: issue=#9102 path=/tmp/wt "
               "expected_baseline=weekly-mys actual_head=abc ahead=1 behind=1 "
               "reason=diverged recovery_endpoint=/api/workspace/reset")
        info = fi.failure_info_for_exit(None, msg, -1)
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR, info
        assert info["phase"] == fi.WORKSPACE_PHASE, info
        assert fi.classify_root_cause(info) == "workspace", info
        assert repogit.is_local_baseline_sentinel("local-flow2")
        assert not repogit.is_local_baseline_sentinel("weekly-mys")


from src.kernel.session_manager import db, db_lock
from datetime import datetime, timedelta, timezone

EVT_BASE = 91100


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


@pytest.fixture
def env_c4(monkeypatch):
    with db_lock:
        c = db.cursor()
        for sql in (
                "DELETE FROM agent_tasks WHERE id LIKE 't_flow2c4%'",
                "DELETE FROM events WHERE seq >= 91100 AND seq < 91200",
                "DELETE FROM agent_runtimes WHERE id >= 91100 AND id < 91200",
                "DELETE FROM engine_capabilities WHERE runtime_id >= 91100 AND runtime_id < 91200"):
            try:
                c.execute(sql)
            except Exception:
                pass
        db.commit()
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    yield
    with db_lock:
        c = db.cursor()
        for sql in (
                "DELETE FROM agent_tasks WHERE id LIKE 't_flow2c4%'",
                "DELETE FROM events WHERE seq >= 91100 AND seq < 91200",
                "DELETE FROM agent_runtimes WHERE id >= 91100 AND id < 91200",
                "DELETE FROM engine_capabilities WHERE runtime_id >= 91100 AND runtime_id < 91200"):
            try:
                c.execute(sql)
            except Exception:
                pass
        db.commit()


class TestCombo4ClaimGraceIdleEngine:

    def test_queued_900s_idle_engine_grace_and_claim_now_triggered(self, env_c4, monkeypatch):
        from src.domains.runtime.engine import service as svc
        import src.domains.runtime.engine.local_claimer as lc
        monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO agent_runtimes (id, name, status, healthy, "
                "installed, credential_id, last_seen_at, busy_slots, max_concurrent, "
                "probe_status) VALUES (91101,'eng-c4','online',1,1,0,?,0,4,'ok')",
                (_iso(0),))
            c.execute("INSERT OR REPLACE INTO engine_capabilities "
                      "(runtime_id, tag, max_concurrent, enabled) VALUES (91101,'coding',4,1)")
            c.execute(
                "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
                "pool_engine_ids, pool_engine_source, agent_session_id, issue_session_id, "
                "created_at, agent_type, pool_agent_type, repo_key, event_seq, "
                "pending_since, started_at, errors, attempts, runtime_session_id, prompt, "
                "skill_files, serial_wait_since, no_session_redispatch_count) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("t_flow2c4_claim", "queued", 0, "coding", json.dumps([91101]), "scene",
                 "t_flow2c4-sess", "is-flow2", _iso(svc._STALE_QUEUED_HARD_THRESHOLD + 60),
                 "coding", "coding", "gitcode:x/flow2", EVT_BASE + 1, None, None,
                 "", 0, "", "p", "{}", None, 0))
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, 'gitcode:x/flow2', 'a2a_event', 'running')", (EVT_BASE + 1,))
            db.commit()

        wake = []
        monkey_env = lc
        orig = monkey_env.request_claim_now
        monkey_env.request_claim_now = lambda: wake.append(1) or True
        try:
            svc._check_stale_queued_tasks()
        finally:
            monkey_env.request_claim_now = orig

        with db_lock:
            row = db.cursor().execute(
                "SELECT status, errors FROM agent_tasks WHERE id='t_flow2c4_claim'").fetchone()
        status, errors = row
        assert status == "queued", f"900s 排队 + 空闲引擎应先授予宽限，实际 {status}"
        assert svc._UNCLAIMED_GRACE_MARKER in (errors or ""), errors
        assert wake, "授予宽限时必须触发 request_claim_now"
        got = svc.claim_by_tag("coding", 91101)
        assert got and got["id"] == "t_flow2c4_claim", got


MD = "https://gitcode.com/user-attachments/files/11461441/spec.md"


class TestCombo5AttachmentChain:

    def test_comment_attachment_transfer_and_pending_redirect(self, monkeypatch, tmp_path):
        import src.domains.runtime.issues_center as ic
        import src.api.server_common as sc

        BASE = "https://grape.test"
        OWNER, REPO = "ownflow2", "repoflow2"
        monkeypatch.setattr(ic, "WORKSPACE_DIR", str(tmp_path / "ws"))
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
        monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url",
                            lambda: BASE)

        import src.domains.runtime.issues_center as dic
        with monkeypatch.context() as mp:
            mp.setattr("src.domains.mgmt.public.get_gitcode_token",
                       lambda repo_key="": "tk", raising=False)

            class _FakeClient:
                def download_user_attachment_file(self, url, **kw):
                    return {"content": b"# spec", "content_type": "text/markdown",
                            "size": 6}

            mp.setattr("src.domains.runtime.vcs.api_client.create_client",
                       lambda repo_key, token="": _FakeClient())
            mp.setattr(dic, "_attach_list", lambda o, r, n: [])
            saved = []

            def fake_save(owner, repo, issue_number, filename, content):
                saved.append((filename, content))
                return f"{BASE}/static/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"

            mp.setattr(dic, "_attach_save", fake_save)
            r = dic._collect_issue_comment_file_attachments(
                OWNER, REPO, 9103, [{"id": 206239385, "body": f"见文档 {MD}"}])
        assert r["failed"] == [], r
        assert len(r["ok"]) == 1 and r["ok"][0]["url"].endswith(r["ok"][0]["filename"])
        assert saved and saved[0][1] == b"# spec"

        url = ic._attach_save(OWNER, REPO, "pending", "legacy.txt", b"data")
        assert "/pending/" in url
        body = f"正文\n\n## 附件\n[legacy.txt]({url})"
        out = ic.rewrite_pending_attachment_urls(body, OWNER, REPO, 9103)
        assert "/pending/" not in out
        assert f"{BASE}/static/issue_attachments/{OWNER}/{REPO}/9103/legacy.txt" in out
        ic._attach_save(OWNER, REPO, 9103, "legacy.txt", b"data2")
        list_urls = [a["url"] for a in ic._attach_list(OWNER, REPO, 9103)]
        assert list_urls == [f"{BASE}/static/issue_attachments/{OWNER}/{REPO}/9103/legacy.txt"]

        target = ic.resolve_pending_attachment_redirect(OWNER, REPO, "legacy.txt")
        assert target is not None, "旧 pending/ 链接应解析到正式归档 URL"
        app = sc.IssueAttachmentStaticFiles(directory=str(tmp_path))
        resp = asyncio.run(app.get_response(
            f"{OWNER}/{REPO}/pending/legacy.txt", {"type": "http", "method": "GET"}))
        assert resp.status_code == 302
        assert resp.headers["location"] == target
