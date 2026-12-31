from __future__ import annotations

import uuid
from datetime import datetime, timezone

from src.kernel import db_registry

NOW = datetime.now(timezone.utc).isoformat()


def _mk_cred_provider(scope="user"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"p-{uuid.uuid4().hex[:8]}", "sandbox",
             "cubesandbox", "active", scope, "owner-7991", str(uuid.uuid4()), NOW))
        cid = int(c.lastrowid)
        pid = f"prv-{uuid.uuid4().hex[:12]}"
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "p7991", "cubesandbox", "https://cube.test", "enc:key", "{}", 1, 10,
             cid, str(uuid.uuid4()), "review", NOW, NOW, "tester", "", "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, cid, "primary", "tester", NOW))
        db.commit()
    return cid, pid


def _cleanup(pid, cid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for t in ("grape_t_engine_template_binding_suppressions",
                  "grape_t_engine_template_binding",
                  "grape_t_sandbox_template_tombstones",
                  "grape_t_sandbox_worker_jobs",
                  "grape_t_sandbox_templates",
                  "grape_t_sandbox_provider_workers"):
            c.execute(f"DELETE FROM {t} WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_scan_new_user_template_policy_and_tombstone():
    from src.domains.mgmt import public
    cid, pid = _mk_cred_provider("user")
    try:
        out = public.reconcile_sandbox_scan_result(
            pid, [{"template_id": "t1", "name": "n1", "status": "ready"}], actor="t")
        assert out["added"] == 1
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT review_status, enabled, source, visibility, source_status, probe_status "
                      "FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id='t1'", (pid,))
            row = c.fetchone()
        assert row[:5] == ("published", 1, "worker-scan", "user", "ready"), row
        assert row[5] == "pending"
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs WHERE provider_id=? AND job_type='probe'", (pid,))
            assert int(c.fetchone()[0] or 0) == 1
        public.record_sandbox_template_tombstone(pid, "t2", now=NOW)
        out2 = public.reconcile_sandbox_scan_result(
            pid, [{"template_id": "t1", "name": "n1", "status": "ready"},
                  {"template_id": "t2", "name": "n2", "status": "ready"}], actor="t")
        assert out2["added"] == 0
        assert not public.sandbox_template_id(pid, "t2")
    finally:
        _cleanup(pid, cid)


def test_manual_binding_preserved_and_unbind_suppressed(monkeypatch):
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "tpl1", pid, "ref1", 1, "worker-scan", "published", "user",
                 "pending", "ready", NOW, NOW))
            c.execute(
                "INSERT INTO grape_t_engine_template_binding "
                "(id, provider_id, engine_type, template_id, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_row_uid(), pid, "hermes", tpl_db, "manual", NOW, NOW))
            db.commit()
        out = public.update_sandbox_template_scan(
            pid, "ref1", name="tpl1", now=NOW, probe_done=True, probe_ok=True,
            engines=[], source="worker-report", visibility="user")
        assert out == tpl_db
        assert public.sandbox_template_ready(pid, "hermes", "ref1") == (True, "ready")
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT probe_status, engines FROM grape_t_sandbox_templates WHERE id=?", (tpl_db,))
            assert c.fetchone() == ("ok", "[]")
            c.execute("SELECT status, engine_version FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND engine_type='hermes' AND template_id=?", (pid, tpl_db))
            assert c.fetchone() == ("manual", "")
        public.record_sandbox_binding_suppression(pid, "hermes", tpl_db, now=NOW)
        assert public.sandbox_binding_suppressed(pid, "hermes", tpl_db)
        assert public.clear_sandbox_binding_suppression(pid, "hermes", tpl_db) == 1
        assert not public.sandbox_binding_suppressed(pid, "hermes", tpl_db)
    finally:
        _cleanup(pid, cid)


def test_runtime_report_aligns_scope_tombstone_and_schedules():
    from src.domains.runtime.routes import runtime as rr
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")

    class _Req:
        class _C:
            host = "127.0.0.1"
        client = _C()
        headers = {}  # noqa: RUF012 - minimal request stub for the report route

    try:
        from src.domains.mgmt import public
        public.record_sandbox_template_tombstone(pid, "tpl-deleted", now=NOW)
        body = rr.SandboxProviderReportBody(
            platform="cubesandbox",
            templates=[{"template_id": "tpl-a", "name": "A", "status": "ready"},
                       {"template_id": "tpl-deleted", "name": "D", "status": "ready"}],
            template_engines=[])
        out = rr.sandbox_provider_report(body, request=_Req(), credential_id=cid)
        assert out["probe_jobs_scheduled"] == 1, out
        with db_lock:
            c = db.cursor()
            c.execute("SELECT template_id, source, visibility, review_status, enabled, "
                      "probe_status, source_status FROM grape_t_sandbox_templates "
                      "WHERE provider_id=? ORDER BY template_id", (pid,))
            rows = c.fetchall()
        assert len(rows) == 1 and rows[0][0] == "tpl-a"
        assert rows[0][1:3] == ("worker-report", "user")
        assert rows[0][3:6] == ("published", 1, "pending")
        assert rows[0][6] == "ready"
    finally:
        _cleanup(pid, cid)


def test_owner_probe_route_and_delete_tombstone(monkeypatch):
    from src.domains.mgmt.routes import settings as st
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "tpl-probe", pid, "ref-probe", 1, "worker-scan", "published",
                 "user", "pending", "ready", NOW, NOW))
            db.commit()
        monkeypatch.setattr(st, "_sb_cred_report_owner", lambda cid_, user: True)
        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_probe._probe_capacity_admission",
            lambda pid_: None)
        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_probe._recover_stale_probe_jobs",
            lambda pid_: None)
        user = {"id": 1, "username": "owner-7991", "is_admin": 0}
        out = st.probe_sandbox_template(tpl_db, body=None, user=user)
        assert out["status"] == "queued" and out["job_id"]
        out2 = st.probe_sandbox_template(tpl_db, body=None, user=user)
        assert out2["reused"] is True and out2["job_id"] == out["job_id"]
        st.delete_sandbox_template(tpl_db, user=user)
        from src.domains.mgmt import public
        assert public.sandbox_template_tombstoned(pid, "ref-probe")
    finally:
        _cleanup(pid, cid)

def test_binding_helpers_portable_placeholders():
    """Public binding helpers work on the single-db SQLite path (portable placeholders)."""
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "tpl-bind", pid, "ref-bind", 0, "worker-scan", "draft", "user",
                 "pending", "ready", NOW, NOW))
            db.commit()
        assert public.upsert_sandbox_template_binding(
            pid, "hermes", tpl_db, "1.0", NOW) == "inserted"
        assert public.upsert_sandbox_template_binding(
            pid, "hermes", tpl_db, "1.1", NOW) == "updated"
        assert public.bind_manual_sandbox_template_binding(
            pid, "hermes", tpl_db, NOW) == "updated"
        assert public.upsert_sandbox_template_binding(
            pid, "hermes", tpl_db, "1.2", NOW) == "manual"
        assert public.unbind_sandbox_template_binding(pid, "hermes", tpl_db, NOW) == 1
        assert public.sandbox_binding_suppressed(pid, "hermes", tpl_db)
        assert public.upsert_sandbox_template_binding(
            pid, "hermes", tpl_db, "1.3", NOW) == "suppressed"
    finally:
        _cleanup(pid, cid)


def test_probe_terminal_failure_keeps_governance_state():
    from src.domains.mgmt import public
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        public.reconcile_sandbox_scan_result(
            pid, [{"template_id": "t-pf", "name": "nf", "status": "ready"}], actor="t")
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id='t-pf'", (pid,))
            tpl_db = str(c.fetchone()[0])
            c.execute("SELECT id FROM grape_t_sandbox_worker_jobs WHERE provider_id=? AND template_db_id=? "
                      "AND job_type='probe'", (pid, tpl_db))
            job_id = str(c.fetchone()[0])
            c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='running', claimed_by='w-pf', "
                      "attempt=1, max_attempts=1 WHERE id=?", (job_id,))
            db.commit()
        out = public.report_sandbox_probe_job(
            job_id, worker_name="w-pf", status="failed", error="engine boom")
        assert out["status"] in ("failed", "dead_letter") and out.get("ignored") is not True
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT review_status, enabled, probe_status, source_status "
                      "FROM grape_t_sandbox_templates WHERE id=?", (tpl_db,))
            row = c.fetchone()
        assert row == ("published", 1, "failed", "ready"), row
    finally:
        _cleanup(pid, cid)


def test_scan_report_does_not_change_governance_state():
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "t-dis", pid, "ref-dis", 0, "worker-scan", "draft", "user",
                 "failed", "ready", NOW, NOW))
            db.commit()
        public.update_sandbox_template_scan(
            pid, "ref-dis", name="t-dis", now=NOW, probe_done=True, probe_ok=True,
            engines=[], source="worker-report", visibility="user")
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT review_status, enabled, probe_status FROM grape_t_sandbox_templates WHERE id=?", (tpl_db,))
            assert c.fetchone() == ("draft", 0, "ok")
    finally:
        _cleanup(pid, cid)


def test_scan_existing_pending_template_still_schedules_probe():
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "t-existing", pid, "ref-existing", 1, "worker-scan", "published",
                 "user", "pending", "ready", NOW, NOW))
            db.commit()
        out = public.reconcile_sandbox_scan_result(
            pid, [{"template_id": "ref-existing", "name": "t-existing", "status": "ready"}],
            actor="t")
        assert out["added"] == 0
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND template_db_id=? AND job_type='probe'",
                      (pid, tpl_db))
            assert int(c.fetchone()[0] or 0) == 1
    finally:
        _cleanup(pid, cid)


def test_owner_probe_conflict_returns_409(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt import public
    from src.domains.mgmt.routes import settings as st
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "tpl-conflict", pid, "ref-conflict", 1, "worker-scan", "published",
                 "user", "pending", "ready", NOW, NOW))
            db.commit()
        monkeypatch.setattr(st, "_sb_cred_report_owner", lambda cid_, user: True)
        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_probe._probe_capacity_admission",
            lambda pid_: None)
        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_probe._recover_stale_probe_jobs",
            lambda pid_: None)
        monkeypatch.setattr(
            public, "enqueue_sandbox_template_probe_job",
            lambda *args, **kwargs: {"job_id": "", "inserted": 0, "status": "conflict"})
        try:
            st.probe_sandbox_template(
                tpl_db, body=None, user={"id": 1, "username": "owner-7991", "is_admin": 0})
            raise AssertionError("expected HTTPException")
        except HTTPException as exc:
            assert exc.status_code == 409
            assert exc.detail.get("error_code") == "PROBE_ENQUEUE_CONFLICT"
    finally:
        _cleanup(pid, cid)


def test_settings_bind_unbind_routes_use_public_helpers(monkeypatch):
    from src.domains.mgmt import public
    from src.domains.mgmt.routes import settings as st
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        tpl_db = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tpl_db, "tpl-bind-route", pid, "ref-bind-route", 1, "worker-scan",
                 "published", "user", "pending", "ready", NOW, NOW))
            db.commit()
        monkeypatch.setattr(st, "_sb_cred_report_owner", lambda cid_, user: True)
        user = {"id": 1, "username": "owner-7991", "is_admin": 0}
        st.bind_engine(tpl_db, {"engine_type": "hermes"}, user=user)
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT status FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND engine_type='hermes' AND template_id=?",
                      (pid, tpl_db))
            assert c.fetchone() == ("manual",)
        st.unbind_engine(tpl_db, "hermes", user=user)
        assert public.sandbox_binding_suppressed(pid, "hermes", tpl_db)
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT COUNT(*) FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND engine_type='hermes' AND template_id=?",
                      (pid, tpl_db))
            assert int(c.fetchone()[0] or 0) == 0
    finally:
        _cleanup(pid, cid)


def test_migration_adds_columns_and_tables_to_legacy_schema():
    import sqlite3

    from src.domains.mgmt.migrations.sandbox_template_columns import (
        ensure_sandbox_template_columns,
        verify_sandbox_template_columns,
    )
    from src.kernel.ddl_safety import table_columns
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_sandbox_templates (id TEXT PRIMARY KEY, name TEXT)")
    ensure_sandbox_template_columns(conn)
    cols = set(table_columns(conn.cursor(), "grape_t_sandbox_templates"))
    assert {"source", "review_status", "visibility"} <= cols, cols
    verify_sandbox_template_columns(conn)
    conn.close()


def test_runtime_report_with_template_engines_on_sqlite():
    """P1-2: non-empty template_engines must not 500 on the single-db SQLite path."""
    from src.domains.runtime.routes import runtime as rr
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")

    class _Req:
        class _C:
            host = "127.0.0.1"
        client = _C()
        headers = {}  # noqa: RUF012 - minimal request stub

    try:
        body = rr.SandboxProviderReportBody(
            platform="cubesandbox",
            templates=[{"template_id": "tpl-eng", "name": "Eng", "status": "ready"}],
            template_engines=[{"template_id": "tpl-eng",
                               "engines": [{"engine": "hermes", "version": "1.0"}]}])
        out = rr.sandbox_provider_report(body, request=_Req(), credential_id=cid)
        assert out["status"] == "ok", out
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id FROM grape_t_sandbox_templates "
                      "WHERE provider_id=? AND template_id='tpl-eng'", (pid,))
            row = c.fetchone()
            assert row, "template not created"
            c.execute("SELECT status FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND template_id=? AND engine_type='hermes'",
                      (pid, row[0]))
            assert c.fetchone() == ("detected",)
    finally:
        _cleanup(pid, cid)


def test_worker_template_list_excludes_missing_and_failed():
    """P1-3: runtime=1 template query must not hand missing/failed templates to workers."""
    import hashlib
    from src.domains.mgmt.routes import settings as st
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    token = f"rta_test_{uuid.uuid4().hex}"
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET token_hash=? WHERE id=?",
                      (hashlib.sha256(token.encode()).hexdigest(), cid))
            for tid, status in (("ready-1", "ready"), ("missing-1", "missing"),
                                ("failed-1", "failed")):
                c.execute(
                    "INSERT INTO grape_t_sandbox_templates "
                    "(id, name, provider_id, template_id, enabled, source, review_status, "
                    "visibility, probe_status, source_status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (new_row_uid(), tid, pid, tid, 1, "worker-scan", "published", "user",
                     "pending", status, NOW, NOW))
            db.commit()

        class _Req:
            headers = {"authorization": f"Bearer {token}"}
            query_params = {}

        out = st.list_sandbox_templates(_Req(), provider_id=pid, runtime=1, page_size=0)
        tids = {r["template_id"] for r in out["templates"]}
        assert tids == {"ready-1"}, tids
    finally:
        _cleanup(pid, cid)


def test_expand_templates_skips_missing_and_unavailable():
    """P1-3 defense in depth: cloud_worker does not expand missing/failed/unavailable templates."""
    from src.domains.runtime.engine.cloud_worker import _expand_templates
    base = {
        "platform": "cubesandbox", "scope": "global", "provider_id": "p1",
        "provider_name": "prov", "template_id": "t-ready", "id": "id-ready",
        "name": "Ready", "engines": '["hermes"]', "source_status": "ready",
    }
    rows = [
        base,
        dict(base, template_id="t-missing", id="id-missing", name="Missing",
             source_status="missing"),
        dict(base, template_id="t-failed", id="id-failed", name="Failed",
             source_status="failed"),
        dict(base, template_id="t-unavailable", id="id-unavailable", name="Unavailable",
             available_for_task=False),
        dict(base, template_id="t-disabled", id="id-disabled", name="Disabled",
             effective_status="disabled"),
    ]
    out = _expand_templates(rows)
    import json
    assert [json.loads(r["runtime_info"])["template_id"] for r in out] == ["t-ready"], out


def test_manual_create_template_visibility_follows_provider_scope(monkeypatch):
    """P2-4: manual template creation writes visibility/source/review_status explicitly."""
    from src.domains.mgmt.routes import settings as st
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        monkeypatch.setattr(st, "_sb_cred_report_owner", lambda cid_, user: True)
        monkeypatch.setattr(st, "_enqueue_template_check", lambda *a, **k: None)
        body = st.SandboxTemplateBody(
            name="t-manual", provider_id=pid, template_id="ref-manual")
        user = {"id": 1, "username": "owner-7991", "is_admin": 0}
        out = st.create_sandbox_template(body, user=user)
        assert out["status"] == "created", out
        with db_lock:
            c = db.cursor()
            c.execute("SELECT source, review_status, visibility, source_status "
                      "FROM grape_t_sandbox_templates WHERE id=?", (out["id"],))
            row = c.fetchone()
        assert row == ("manual", "published", "user", "unknown"), row
    finally:
        _cleanup(pid, cid)


def test_probe_sweep_schedules_pending_ready_template():
    """P2-5: periodic sweep can recover a pending template without a fresh worker report."""
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_row_uid(), "tpl-sweep", pid, "ref-sweep", 1, "worker-report",
                 "published", "user", "pending", "ready", NOW, NOW))
            db.commit()
        res = public.schedule_sandbox_template_probe_jobs(pid)
        assert res["scheduled"] == 1, res
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND job_type='probe'", (pid,))
            assert int(c.fetchone()[0] or 0) == 1
    finally:
        _cleanup(pid, cid)


def test_probe_sweep_schedules_partial_ready_template():
    """partial probe results trigger follow-up probe scheduling."""
    from src.domains.mgmt import public
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    cid, pid = _mk_cred_provider("user")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source, review_status, "
                "visibility, probe_status, source_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_row_uid(), "tpl-partial", pid, "ref-partial", 1, "worker-report",
                 "published", "user", "partial", "ready", NOW, NOW))
            db.commit()
        res = public.schedule_sandbox_template_probe_jobs(pid)
        assert res["scheduled"] == 1, res
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND job_type='probe'", (pid,))
            assert int(c.fetchone()[0] or 0) == 1
    finally:
        _cleanup(pid, cid)
