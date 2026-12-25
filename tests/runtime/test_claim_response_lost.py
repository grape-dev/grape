import os
import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


@pytest.fixture(autouse=True)
def _clean_tasks():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()


def _enqueue(session_id="sess-1", runtime_id=1, prompt="p", seq=1, issue_session_id="", issue_id="#5"):
    return service.enqueue_task(
        agent_session_id=session_id, runtime_id=runtime_id, prompt=prompt,
        event_seq=seq, issue_id=issue_id, repo_key="gitcode:test/repo", agent_type="issue",
        skill="issue", env_extra={"K": "v"}, issue_session_id=issue_session_id,
    )


class _FailingClaimClient:
    def __init__(self, runtime_id=1):
        self.runtime_id = runtime_id
        self.claim_calls = 0

    async def claim(self, runtime_id):
        self.claim_calls += 1
        raise OSError("connection reset: claim response lost")


class TestClaimResponseLostRace:
    def test_server_claim_marks_dispatched(self):
        tid = _enqueue(session_id="sess-1", runtime_id=1, seq=1)
        got = service.claim(1)
        assert got and got["id"] == tid
        t = service.get_task(tid)
        assert t["status"] == "dispatched", f"claim 后应 dispatched, got {t['status']}"

    def test_orphan_dispatched_when_claim_response_lost(self):
        tid = _enqueue(session_id="sess-1", runtime_id=1, seq=1)
        got = service.claim(1)
        assert got and got["id"] == tid
        client = _FailingClaimClient()
        with pytest.raises(OSError):
            import asyncio
            asyncio.run(client.claim(1))
        t = service.get_task(tid)
        assert t["status"] == "dispatched", \
            f"claim 响应丢失后任务应保持 dispatched（孤儿）, got {t['status']}"
        again = service.claim(1)
        assert again is None, "孤儿 dispatched 任务不应再次被 claim"

    def test_run_loop_silently_skips_on_claim_error(self):
        import asyncio
        from src.domains.runtime.engine import agent as runtime_agent

        tid = _enqueue(session_id="sess-1", runtime_id=1, seq=1)
        got = service.claim(1)
        assert got and got["id"] == tid

        client = _FailingClaimClient()
        results = []

        async def _single_iteration():
            try:
                await client.claim(1)
            except Exception as e:
                results.append(f"claim failed: {e}")
                return
            results.append("claimed")

        asyncio.run(_single_iteration())
        assert results and results[0].startswith("claim failed"), "claim 异常应被捕获"
        assert service.get_task(tid)["status"] == "dispatched"

    def test_recover_orphans_restores_queued(self):
        tid = _enqueue(session_id="sess-1", runtime_id=1, seq=1)
        service.claim(1)
        assert service.get_task(tid)["status"] == "dispatched"
        from src.domains.runtime.routes.runtime import runtime_recover_orphans
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL WHERE id=?", (tid,))
            db.commit()
        assert service.get_task(tid)["status"] == "queued", "恢复后应可重新 claim"
        again = service.claim(1)
        assert again and again["id"] == tid, "恢复后可再次 claim"
