"""PR #4478 P1：Worker scan 截断显式标记 + 沙箱台账终态回写（runtime 侧）。

覆盖：
1. ``cloud_worker.scan`` 不再静默 ``[:500]``：全量上报；超过安全上限时
   ``templates_truncated=True`` + ``templates_total``（mgmt reconcile 据此跳过
   missing/禁用判定）；
2. ``admin_mark_sandbox_terminal``：kill_sandbox 结果按 sandbox_id 写
   state=killed/kill_failed + terminal_reason，幂等（已终态/他 provider 不改写）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cloud_worker as cw
from src.kernel import db_registry

SID = "p1-4478-rt-sbx"
SID2 = "p1-4478-rt-sbx-failed"
PID = "p1-4478-rt-prov"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _Client:
    async def sandbox_provider_report(self, **_kw):
        return {}


class _Adapter:
    def __init__(self, n: int):
        self.n = n

    def list_templates(self, _cfg):
        return [{"template_id": f"tpl-{i}", "name": f"tpl-{i}", "status": "ready"}
                for i in range(self.n)]


def _run_scan(monkeypatch, n: int, limit: int) -> dict:
    monkeypatch.setattr(cw, "_SCAN_TEMPLATE_REPORT_LIMIT", limit)
    monkeypatch.setattr(cw, "_worker_job_adapter", lambda _p: _Adapter(n))
    handlers = cw._WorkerJobHandlers(client=_Client(), device="p1-worker")
    return asyncio.run(handlers.scan({"platform": "cubesandbox"}, payload={}))


def test_scan_reports_full_snapshot_without_silent_truncation(monkeypatch):
    out = _run_scan(monkeypatch, 3, 10)
    assert out["scanned"] == 3 and out["valid"] == 3
    assert [t["template_id"] for t in out["templates"]] == ["tpl-0", "tpl-1", "tpl-2"]
    assert out["templates_total"] == 3
    assert out["templates_truncated"] is False


def test_scan_over_limit_marks_truncated_explicitly(monkeypatch):
    out = _run_scan(monkeypatch, 3, 2)
    assert out["scanned"] == 3, "scanned 是平台真实模板数，不随上报上限缩水"
    assert out["templates_total"] == 3
    assert out["templates_truncated"] is True, "截断必须显式标记，不能静默丢模板"
    assert len(out["templates"]) == 2


@pytest.fixture()
def _ledger_setup():
    with db_registry.cursor_for("runtime", write=True) as c:
        for sid in (SID, SID2):
            c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))
            c.execute(
                "INSERT INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
                "created_at, last_refresh_at, desired_state, observed_at, generation, "
                "task_id, terminal_reason, tombstone_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"p1-rt-row-{sid}", "25", "gitcode:p1/test", sid, "cubesandbox", PID,
                 "running", _now(), _now(), "running", _now(), 1, "", "", ""))
    try:
        yield
    finally:
        with db_registry.cursor_for("runtime", write=True) as c:
            for sid in (SID, SID2):
                c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))


def _row(sid: str):
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT state, terminal_reason, tombstone_at FROM "
                  "grape_t_cloud_sandboxes WHERE sandbox_id=?", (sid,))
        return c.fetchone()


def test_mark_sandbox_terminal_writes_killed_and_reason(_ledger_setup):
    from src.domains.runtime.public import admin_mark_sandbox_terminal

    n = admin_mark_sandbox_terminal(
        SID, "killed", _now(), "worker kill job", PID,
        terminal_reason="worker_kill_succeeded")
    assert n == 1
    row = _row(SID)
    assert row[0] == "killed"
    assert row[1] == "worker_kill_succeeded"
    assert row[2], "终态时间戳必须写入"


def test_mark_sandbox_terminal_is_idempotent_and_scoped(_ledger_setup):
    from src.domains.runtime.public import admin_mark_sandbox_terminal

    assert admin_mark_sandbox_terminal(
        SID, "killed", _now(), "", PID, terminal_reason="worker_kill_succeeded") == 1
    # 已终态：重复回报不改写（含 terminal_reason）
    assert admin_mark_sandbox_terminal(
        SID, "kill_failed", _now(), "", PID, terminal_reason="late_retry") == 0
    row = _row(SID)
    assert row[0] == "killed" and row[1] == "worker_kill_succeeded"
    # 他 provider 的行不允许改写
    assert admin_mark_sandbox_terminal(
        SID, "killed", _now(), "", "other-provider",
        terminal_reason="worker_kill_succeeded") == 0
    # kill_failed（待重试态）允许被后续成功 kill 推进为 killed
    assert admin_mark_sandbox_terminal(
        SID2, "kill_failed", _now(), "platform timeout", PID,
        terminal_reason="worker_kill_failed") == 1
    assert _row(SID2)[0] == "kill_failed"
    assert admin_mark_sandbox_terminal(
        SID2, "killed", _now(), "", PID, terminal_reason="worker_kill_succeeded") == 1
    assert _row(SID2)[0] == "killed"