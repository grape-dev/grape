import pytest

from src.kernel.session_manager import db, db_lock
from src.api import session_store


@pytest.fixture(autouse=True)
def _clean_issue_sessions():
    with db_lock:
        db.cursor().execute("DELETE FROM issue_agent_session WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM issue_agent_session WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        db.commit()


class TestGuardIssueSessionPointer:
    def test_same_engine_passthrough(self):
        isess = {"runtime_session_id": "ses_op_1", "session_engine": "opencode"}
        assert session_store.guard_issue_session_pointer(isess, "opencode") == "ses_op_1"

    def test_cross_engine_dropped(self):
        isess = {"runtime_session_id": "ses_op_1", "session_engine": "opencode"}
        assert session_store.guard_issue_session_pointer(isess, "hermes") == ""

    def test_unknown_pointer_engine_passthrough(self):
        isess = {"runtime_session_id": "ses_legacy", "session_engine": ""}
        assert session_store.guard_issue_session_pointer(isess, "hermes") == "ses_legacy"

    def test_unknown_current_engine_passthrough(self):
        isess = {"runtime_session_id": "ses_op_1", "session_engine": "opencode"}
        assert session_store.guard_issue_session_pointer(isess, "") == "ses_op_1"

    def test_empty_pointer_returns_empty(self):
        isess = {"runtime_session_id": "", "session_engine": "opencode"}
        assert session_store.guard_issue_session_pointer(isess, "hermes") == ""

    def test_none_isess_tolerated(self):
        assert session_store.guard_issue_session_pointer(None, "hermes") == ""


class TestSessionEngineColumn:
    def test_get_or_create_returns_engine_field(self):
        s = session_store.get_or_create_issue_session("gitcode:org/g1", "coding", "#7")
        assert s.get("session_engine") == ""

    def test_update_issue_session_writes_engine(self):
        s = session_store.get_or_create_issue_session("gitcode:org/g1", "coding", "#7")
        session_store.update_issue_session(s["id"], runtime_session_id="ses_h_1", session_engine="hermes")
        s2 = session_store.get_issue_session("gitcode:org/g1", "coding", "#7")
        assert s2["runtime_session_id"] == "ses_h_1"
        assert s2["session_engine"] == "hermes"

    def test_overwrite_cross_engine_pointer(self):
        s = session_store.get_or_create_issue_session("gitcode:org/g1", "coding", "#7")
        session_store.update_issue_session(s["id"], runtime_session_id="ses_op_1", session_engine="opencode")
        session_store.update_issue_session(s["id"], runtime_session_id="ses_h_1", session_engine="hermes")
        s2 = session_store.get_issue_session("gitcode:org/g1", "coding", "#7")
        assert s2["runtime_session_id"] == "ses_h_1"
        assert s2["session_engine"] == "hermes"


class TestClaimGuardAndDeadSession:
    _ENGINES = [
        (2142, "hermes"),
        (2143, "codearts"),
    ]

    @pytest.fixture(autouse=True)
    def _setup_engines(self):
        with db_lock:
            c = db.cursor()
            for rid, name in self._ENGINES:
                c.execute(
                    "INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, worker_version, last_seen_at) "
                    "VALUES (?,?,0,'online','',datetime('now'))", (rid, name))
                c.execute(
                    "INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)", (rid,))
            db.commit()
        yield

    def _claim(self, engine_rid):
        from src.domains.runtime.engine import service
        return service.claim_by_tag("all", engine_rid)

    def _setup_task(self, runtime_id, ptr_engine, sid="ses_op_1"):
        from src.domains.runtime.engine import service
        s = session_store.get_or_create_issue_session("gitcode:org/g2", "coding", "#9")
        session_store.update_issue_session(s["id"], runtime_session_id=sid, session_engine=ptr_engine)
        service.enqueue_task(
            agent_session_id=f"claim-guard-test-{ptr_engine}-{sid}", runtime_id=runtime_id,
            pool_agent_type="coding" if not runtime_id else "",
            pool_tag="all" if not runtime_id else "",
            prompt="t", cwd=".", runtime_session_id=sid, event_type="",
            account="", user_id=0, agent_type="coding", skill="", skill_path="",
            skill_id=0, server_url="", issue_session_id=s["id"],
            repo_key="gitcode:org/g2", issue_id="#9", event_seq=0,
        )
        with db_lock:
            row = db.cursor().execute(
                "SELECT id FROM agent_tasks WHERE issue_session_id=? ORDER BY created_at DESC LIMIT 1",
                (s["id"],)).fetchone()
        return row[0], s["id"]

    def test_claim_drops_cross_engine_pointer(self):
        from src.domains.runtime.engine import service
        task_id, _ = self._setup_task(runtime_id=0, ptr_engine="opencode")
        task = self._claim(2142)
        assert task is not None
        assert task["runtime_session_id"] == "", "claim 应置空跨引擎指针"

    def test_claim_keeps_same_engine_pointer(self):
        from src.domains.runtime.engine import service
        task_id, _ = self._setup_task(runtime_id=0, ptr_engine="hermes")
        task = self._claim(2142)
        assert task is not None
        assert task["runtime_session_id"] == "ses_op_1", "同家引擎指针应保留"

    def test_claim_keeps_unknown_engine_pointer(self):
        from src.domains.runtime.engine import service
        task_id, _ = self._setup_task(runtime_id=0, ptr_engine="")
        task = self._claim(2142)
        assert task is not None
        assert task["runtime_session_id"] == "ses_op_1", "引擎未知应放行"

    def test_dead_session_clears_pointer_and_engine(self):
        from src.domains.runtime.engine import service
        s = session_store.get_or_create_issue_session("gitcode:org/g2", "coding", "#9")
        self._isid = s["id"]
        session_store.update_issue_session(s["id"], runtime_session_id="ses_h_2", session_engine="hermes")
        with db_lock:
            for i in range(2):
                db.cursor().execute(
                    "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, cwd, "
                    "runtime_session_id, event_type, account, user_id, agent_type, repo_key, issue_id, "
                    "issue_session_id, status, exit_code, errors, created_at) VALUES "
                    f"('t_hist{i}', 'hist{i}', 0, 't', '.', 'ses_h_2', '', '', 0, 'coding', "
                    f"'gitcode:org/g2', '#9', ?, 'failed', -1, '[]', datetime('now', ?))",
                    (self._isid, f"-{3-i} minutes"))
            db.commit()
        task_id, _ = self._setup_task(runtime_id=0, ptr_engine="hermes", sid="ses_h_2")
        service.fail_task(task_id, "simulated timeout", exit_code=-1)
        s2 = session_store.get_issue_session("gitcode:org/g2", "coding", "#9")
        assert s2["runtime_session_id"] == "", "死 session 检测应清指针"
        assert s2["session_engine"] == "", "死 session 检测应连引擎标记一起清"
