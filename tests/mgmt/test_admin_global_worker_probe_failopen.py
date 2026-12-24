"""probe cleanup 的 Worker 绑定读失败：保持 fail-open，但必须可观测（CS3-02 复核）。

回归口径：
- ``_provider_has_bound_worker`` 读失败仍返回 True（清理不误删/不漏投递）；
- 读失败从静默降级为 warning（provider_id + 异常类型）；
- 读失败写 ``admin_provider_bound_worker_read_failed`` 审计，事后可回答「哪些
  Provider 是因为读失败才被放行清理的」。
"""
from __future__ import annotations

import logging
import uuid

import src.kernel.session_manager as sm
from src.domains.mgmt.admin import global_workers_probe as probe
from src.kernel.session_manager import db, db_lock


class _FailingCursor:
    """只让「provider_workers 计数」这条读失败：审计/其它读写仍走真实库。"""

    def __init__(self, real):
        self._real = real

    def execute(self, sql, *args):
        if "grape_t_sandbox_provider_workers" in sql and "COUNT(*)" in sql:
            raise LookupError("provider_workers count read failed (simulated db jitter)")
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FailingDb:
    """包装真实库游标，命中目标 SQL 才抛错（fail-open 回归专用）。"""

    def __init__(self, real_db):
        self._real_db = real_db

    def cursor(self):
        return _FailingCursor(self._real_db.cursor())

    def __getattr__(self, name):
        return getattr(self._real_db, name)


def _audit_rows(pid: str):
    with db_lock:
        return db.execute(
            "SELECT event_type, detail FROM audit_logs "
            "WHERE detail LIKE ? ORDER BY seq DESC", (f"%{pid}%",)).fetchall()


def _cleanup(pid: str) -> None:
    with db_lock:
        db.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
        db.commit()


def _fail_binding_read(monkeypatch) -> None:
    monkeypatch.setattr(sm, "db", _FailingDb(sm.db))


def test_bound_worker_read_failure_fails_open_with_warning_and_audit(monkeypatch, caplog):
    pid = f"probe-bind-{uuid.uuid4().hex[:12]}"
    _fail_binding_read(monkeypatch)
    try:
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            assert probe._provider_has_bound_worker(pid) is True, "读失败必须 fail-open"
        warned = [r for r in caplog.records
                  if pid in r.getMessage() and "binding check failed" in r.getMessage()]
        assert warned, "读失败必须留下含 provider_id 的 warning"
        rows = _audit_rows(pid)
        assert rows, "读失败必须写 fail-open 审计"
        assert rows[0][0] == "admin_provider_bound_worker_read_failed"
        assert "LookupError" in (rows[0][1] or "")
    finally:
        _cleanup(pid)


def test_cleanup_still_enqueues_when_binding_read_fails(monkeypatch, caplog):
    """fail-open 的业务含义：绑定读抖动不得让本应执行的 cleanup 被静默跳过。"""
    pid = f"probe-bind-{uuid.uuid4().hex[:12]}"
    import src.domains.mgmt.public as mgmt_public
    enqueued: list = []
    _fail_binding_read(monkeypatch)
    monkeypatch.setattr(mgmt_public, "list_active_sandbox_worker_jobs", lambda *a, **k: [])
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda *a, **k: enqueued.append((a, k)))
    try:
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            assert probe._cleanup_stale_probe_sandboxes(pid) == 0
        assert enqueued, "绑定读失败时 cleanup 仍必须投递（fail-open）"
        assert enqueued[0][0][1] == "cleanup"
        assert _audit_rows(pid), "放行必须有审计留痕"
    finally:
        _cleanup(pid)