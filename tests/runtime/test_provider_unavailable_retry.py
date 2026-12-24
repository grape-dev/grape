from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable
from src.domains.runtime.engine import sandbox_setup_retry as ssr
from src.domains.runtime.engine import service as svc
from src.kernel.session_manager import db, db_lock

TID = "t_b1b_provider_unavailable"
REPO = "gitcode:grape-dev/grape"


class _FakeTimer:

    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()
        self.daemon = False

    def start(self):
        _FakeTimer.fired.append((self.delay, self.fn, self.args))

    def cancel(self):
        pass


def _provider_unavailable() -> SandboxProviderUnavailable:
    return SandboxProviderUnavailable(
        "cloud sandbox provider unavailable (fail-closed): "
        "provider_id=5 platform=devbox reason=health_failed",
        provider_id="5", platform="devbox", reason="health_failed")


@pytest.fixture(autouse=True)
def _fixture(monkeypatch):
    monkeypatch.setattr(ssr.threading, "Timer", _FakeTimer)
    monkeypatch.delenv("SANDBOX_SETUP_RETRY_BACKOFFS", raising=False)
    _FakeTimer.fired.clear()
    _clean()
    yield
    _clean()
    _FakeTimer.fired.clear()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM task_messages WHERE task_id=?", (TID,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        except Exception:
            pass
        db.commit()


def _seed_task(status="running", errors=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at, "
            "created_at) "
            "VALUES (?,?,0,?, 'qa', 'a2a_event', ?, 'x', '', '{}', '{}', '#b1b', 0, "
            "1, 1, 'partial', NULL, ?, NULL, '2020-01-01T00:00:00+00:00', "
            "'2020-01-01T00:00:00+00:00')",
            (TID, "sess-b1b", REPO, status,
             json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, result_text, errors FROM agent_tasks WHERE id=?",
            (TID,)).fetchone()


def _stats_entry():
    row = _task_row()
    if not row or not row[3]:
        return None
    for entry in json.loads(row[3]):
        if isinstance(entry, dict) and entry.get("error_code") == ssr.STATS_CODE:
            return entry
    return None



def test_classify_provider_unavailable_by_type():
    cls = ssr.classify_setup_error(_provider_unavailable())
    assert cls == {"reason": ssr.REASON_PROVIDER_UNAVAILABLE,
                   "retryable": True, "matched": "provider_unavailable"}
    assert cls["reason"] == "provider_unavailable"
    assert cls["reason"] in ssr.RETRYABLE_REASONS


def test_classify_type_wins_over_text_branches():
    err = SandboxProviderUnavailable(
        "code=provider_unavailable: invalid api key placeholder", provider_id="5")
    cls = ssr.classify_setup_error(err)
    assert cls["reason"] == ssr.REASON_PROVIDER_UNAVAILABLE
    assert cls["retryable"] is True



@pytest.mark.parametrize("text", [
    "sandbox setup failed: provider_unavailable",
    "sandbox setup failed: cloud provider error code=provider_unavailable "
    "[reason=provider_unavailable]",
    "PROVIDER_UNAVAILABLE: not_in_registry",
])
def test_classify_provider_unavailable_by_text(text):
    cls = ssr.classify_setup_error(RuntimeError(text))
    assert cls["reason"] == ssr.REASON_PROVIDER_UNAVAILABLE
    assert cls["retryable"] is True
    assert cls["matched"] == "provider_unavailable"


def test_format_and_parse_roundtrip_provider_unavailable():
    text = ssr.format_setup_error(_provider_unavailable(), ssr.REASON_PROVIDER_UNAVAILABLE)
    assert ssr.parse_setup_reason(text) == ssr.REASON_PROVIDER_UNAVAILABLE



@pytest.mark.parametrize("text,reason,retryable", [
    ("template tpl-x not found", ssr.REASON_PROVIDER_TEMPLATE, True),
    ("invalid api key for provider", ssr.REASON_USER_CONFIG, False),
    ("quota exceeded for tenant", ssr.REASON_QUOTA_EXCEEDED, True),
    ("no more resource", ssr.REASON_NO_MORE_RESOURCE, True),
    ("boom: unknown failure", ssr.REASON_OTHER, False),
])
def test_existing_reasons_unchanged(text, reason, retryable):
    cls = ssr.classify_setup_error(RuntimeError(text))
    assert cls["reason"] == reason
    assert cls["retryable"] is retryable



def test_provider_unavailable_failure_requeues_not_final():
    _seed_task()
    cls = ssr.classify_setup_error(_provider_unavailable())
    text = ssr.format_setup_error(_provider_unavailable(), cls["reason"])
    svc.fail_task(TID, text, exit_code=-1)

    row = _task_row()
    assert row[0] == "running", "provider_unavailable 不得把任务判死"
    assert row[1] is None, "未写 exit_code（未走终态 failed）"
    assert _FakeTimer.fired, "应排退避回队 Timer"
    assert _FakeTimer.fired[0][0] == 5
    st = _stats_entry()
    assert st and st["reason"] == ssr.REASON_PROVIDER_UNAVAILABLE
    assert st["retryable"] is True
    assert st["failed_count"] == 1 and st["retry_count"] == 1
