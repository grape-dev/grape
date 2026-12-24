from __future__ import annotations

import logging
import uuid


def _admin():
    return {"id": 9, "username": "console-admin", "token_type": "admin"}


def _patch_side_effects(monkeypatch):
    from src.kernel import crypto, worker_package

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    return crypto


def _cleanup(provider_id: str) -> None:
    if not provider_id:
        return
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id=?", (provider_id,))
        cids = [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?",
                  (provider_id,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                  (provider_id,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?",
                  (provider_id,))
        for cid in cids:
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _create_global_devbox(name: str) -> dict:
    from src.domains.mgmt.admin.global_workers_workers import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )

    return admin_create_global_worker(
        GlobalWorkerBody(name=name, platform="devbox", provider_mode="new",
                         endpoint="https://devbox-create.example", api_key="sk-create",
                         extra_config={}, max_sandboxes=5,
                         template_governance="review"),
        request=None, admin=_admin())


def _provider_row(pid: str):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status, validation_error, enabled "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        return c.fetchone()


def _validate_jobs(pid: str) -> list:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred' "
                  "ORDER BY created_at", (pid,))
        return list(c.fetchall() or [])


def test_global_devbox_create_starts_pending_and_enqueues_immediately(monkeypatch):
    _patch_side_effects(monkeypatch)
    name = "gw-devbox-" + uuid.uuid4().hex[:8]
    out = _create_global_devbox(name)
    pid = str(out["provider_id"])
    cid = int(out["id"])
    try:
        assert out["validation_status"] == "pending", out
        assert out["validation_job_id"], out
        assert out["job_id"] == out["validation_job_id"]
        assert out["validation"]["queued"] is True

        row = _provider_row(pid)
        assert row is not None
        assert str(row[0]) == "pending", "签发后必须立即 pending，不能等首次 claim 自愈"
        assert int(row[2]) == 1, "pending 不改变 enabled（Worker 仍可校验）"
        jobs = _validate_jobs(pid)
        assert len(jobs) == 1, f"新建必须立即入队 1 条 validate_cred: {jobs}"
        assert str(jobs[0][1]) == "queued"

        from src.domains.mgmt.public import requeue_provider_validation
        again = requeue_provider_validation(pid, cid, created_by="console-admin")
        assert again["queued"] is True
        assert again["deduplicated"] is True
        assert again["job_id"] == out["job_id"]
        assert len(_validate_jobs(pid)) == 1, "重复调用不得产生第二条 validate_cred"
    finally:
        _cleanup(pid)


def test_global_devbox_enqueue_failure_is_logged_and_visible(monkeypatch, caplog):
    _patch_side_effects(monkeypatch)
    import src.domains.mgmt.public as mgmt_public

    def _boom(*_a, **_kw):
        raise RuntimeError("job queue unavailable")

    monkeypatch.setattr(mgmt_public, "requeue_provider_validation", _boom)
    pid = ""
    try:
        with caplog.at_level(logging.ERROR):
            out = _create_global_devbox("gw-devbox-" + uuid.uuid4().hex[:8])
        pid = str(out["provider_id"])
        validation = out.get("validation") or {}
        assert validation.get("queued") is False, out
        assert validation.get("reason") == "enqueue_exception", out
        assert "job queue unavailable" in str(validation.get("error") or "")
        assert "DEVBOX_VALIDATION_ENQUEUE_FAILED" in (out.get("warnings") or [])
        assert any("devbox validation enqueue crashed" in str(r.message)
                   for r in caplog.records), [r.message for r in caplog.records]
    finally:
        _cleanup(pid)
