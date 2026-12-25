import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import agent
from src.domains.runtime.engine.worker_report_queue import WorkerReportQueue


class _NetErrorClient:

    async def report_messages(self, task_id, messages):
        return {}


class _OkClient:
    async def report_messages(self, task_id, messages):
        return {"status": "ok", "seq_start": 1, "seq_end": len(messages)}


class _TerminalClient:
    async def report_messages(self, task_id, messages):
        return None


@pytest.fixture()
def outbox(tmp_path, monkeypatch):
    q = WorkerReportQueue(path=str(tmp_path / "worker-report-queue.jsonl"))
    monkeypatch.setattr(agent, "_report_queue_obj", q)
    return q


@pytest.fixture(autouse=True)
def clean_streak():
    agent._msg_flush_retry_streak.clear()
    yield
    agent._msg_flush_retry_streak.clear()


def _batch(n=2):
    return [{"type": "log", "data": f"msg-{i}"} for i in range(n)]


def _run(coro):
    return asyncio.run(coro)


class TestFlushPersistAfterStreak:
    def test_below_threshold_keeps_batch_in_memory(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "3")
        out = _run(agent._flush_report_batch(_NetErrorClient(), "t-1", _batch()))
        assert out == "retry"
        assert outbox.size() == 0
        assert agent._msg_flush_retry_streak["t-1"] == 1

    def test_reaches_threshold_persists_and_ok(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "3")
        client = _NetErrorClient()
        tid = "t-2"
        assert _run(agent._flush_report_batch(client, tid, _batch())) == "retry"
        assert _run(agent._flush_report_batch(client, tid, _batch())) == "retry"
        assert outbox.size() == 0
        assert _run(agent._flush_report_batch(client, tid, _batch())) == "ok"
        assert agent._msg_flush_retry_streak.get(tid) is None
        assert outbox.size() == 2
        entries = sorted(outbox.pending(), key=lambda e: e["task_id"])
        for e in entries:
            assert e["kind"] == "messages"
            assert e["task"] == tid
            assert "#msg-" in e["task_id"]
            assert isinstance(e["message"], dict)

    def test_success_resets_streak(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "3")
        tid = "t-3"
        assert _run(agent._flush_report_batch(_NetErrorClient(), tid, _batch())) == "retry"
        assert _run(agent._flush_report_batch(_OkClient(), tid, _batch())) == "ok"
        assert agent._msg_flush_retry_streak.get(tid) is None
        assert _run(agent._flush_report_batch(_NetErrorClient(), tid, _batch())) == "retry"
        assert agent._msg_flush_retry_streak[tid] == 1

    def test_terminal_clears_streak(self, outbox, monkeypatch):
        tid = "t-4"
        assert _run(agent._flush_report_batch(_NetErrorClient(), tid, _batch())) == "retry"
        assert _run(agent._flush_report_batch(_TerminalClient(), tid, _batch())) == "terminal"
        assert agent._msg_flush_retry_streak.get(tid) is None

    def test_persist_survives_process_restart(self, outbox, monkeypatch, tmp_path):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "1")
        assert _run(agent._flush_report_batch(_NetErrorClient(), "t-5", _batch())) == "ok"
        q2 = WorkerReportQueue(path=str(tmp_path / "worker-report-queue.jsonl"))
        assert q2.size() == 2
        real = q2.pending()[0]
        assert real["task"] == "t-5"


class TestPersistFailureKeepsBatch:

    def test_persist_failure_returns_retry_not_ok(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "1")
        monkeypatch.setattr(outbox, "add_many", lambda entries: 0)
        tid = "t-fail"
        assert _run(agent._flush_report_batch(_NetErrorClient(), tid, _batch())) == "retry"
        assert outbox.size() == 0
        assert agent._msg_flush_retry_streak.get(tid) == 1

    def test_persist_exception_also_retry(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "1")

        def _boom(entries):
            raise OSError("disk full")
        monkeypatch.setattr(outbox, "add_many", _boom)
        assert _run(agent._flush_report_batch(_NetErrorClient(), "t-boom", _batch())) == "retry"

    def test_add_many_rolls_back_on_flush_failure(self, tmp_path, monkeypatch):
        q = WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
        monkeypatch.setattr(q, "_flush", lambda: False)
        n = q.add_many([{"kind": "messages", "task_id": f"x-{i}", "task": "x",
                         "message": {}} for i in range(3)])
        assert n == 0
        assert q.size() == 0

    def test_add_many_single_flush(self, tmp_path):
        q = WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
        calls = []
        real_flush = q._flush

        def _spy():
            calls.append(1)
            return real_flush()
        q._flush = _spy
        n = q.add_many([{"kind": "messages", "task_id": f"y-{i}", "task": "y",
                         "message": {"i": i}} for i in range(50)])
        assert n == 50 and len(calls) == 1
        assert WorkerReportQueue(path=str(tmp_path / "q.jsonl")).size() == 50


class TestEnvParsing:
    def test_invalid_persist_after_falls_back_to_3(self, monkeypatch):
        for bad in ("", "abc", "  "):
            monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", bad)
            assert agent._msg_flush_persist_after() == 3

    def test_invalid_env_does_not_break_flush(self, outbox, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "not-a-number")
        assert _run(agent._flush_report_batch(_NetErrorClient(), "t-bad", _batch())) == "retry"

    def test_zero_or_negative_clamped_to_1(self, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "0")
        assert agent._msg_flush_persist_after() == 1


class TestCredentialRevokedClearsStreak:
    def test_revoked_pops_streak(self, outbox, monkeypatch):
        from src.domains.runtime.engine.client import CredentialRevokedError

        class _RevokedClient:
            async def report_messages(self, task_id, messages):
                raise CredentialRevokedError("revoked")

        tid = "t-rev"
        assert _run(agent._flush_report_batch(_NetErrorClient(), tid, _batch())) == "retry"
        assert agent._msg_flush_retry_streak.get(tid) == 1
        with pytest.raises(CredentialRevokedError):
            _run(agent._flush_report_batch(_RevokedClient(), tid, _batch()))
        assert agent._msg_flush_retry_streak.get(tid) is None
