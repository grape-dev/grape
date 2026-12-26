from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock


def _now():
    return datetime.now(timezone.utc)


def _ts(delta: timedelta = timedelta(0)) -> str:
    return (_now() - delta).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't8062-%' OR name LIKE '%t8062%'")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't8062-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't8062-%'")
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE id LIKE 't8062-%'")
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id IN "
                  "(SELECT id FROM runtime_credentials WHERE name LIKE 't8062-%')")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't8062-%'")
        db.commit()


def _cred(name, device, *, status="active", cred_type="worker", owner="t8062",
          last_seen=None, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, owner_id, status, cred_type, platform, last_seen_at, "
            "credential_uid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (hashlib.sha256(name.encode()).hexdigest(), name, device, scope, owner,
             owner_id, status, cred_type, "", last_seen or _ts(), f"uid-{name}"))
        cid = int(c.lastrowid)
        db.commit()
        return cid


def _runtime(cid, name, *, status="online", healthy=1, installed=1, last_seen=None,
             detached=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, version, "
            "healthy, installed, status, last_seen_at, scope, owner_id, "
            "detached_from_scenes_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cid, name, name, "1.0.0", healthy, installed, status,
             last_seen or _ts(timedelta(seconds=5)), "global", "", detached))
        rid = int(c.lastrowid)
        db.commit()
        return rid


def _user():
    return {"id": 8062, "username": "t8062", "auth_type": "jwt", "org_id": ""}


def test_same_device_same_engine_merges_and_cross_device_stays(tmp_path):
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _clean()
    try:
        c1 = _cred("t8062-c1", "t8062-dev-a", last_seen=_ts(timedelta(seconds=3)))
        c2 = _cred("t8062-c2", "t8062-dev-a", last_seen=_ts(timedelta(seconds=8)))
        c3 = _cred("t8062-c3", "t8062-dev-b", last_seen=_ts(timedelta(seconds=4)))
        r1 = _runtime(c1, "t8062-hermes")
        r2 = _runtime(c2, "t8062-hermes", status="offline",
                      last_seen=_ts(timedelta(hours=2)))
        r3 = _runtime(c3, "t8062-hermes")

        d = get_runtime_devices(user=_user(), q="t8062", page=1, page_size=100)
        assert d["dedupe_scope"] == "display_only" and d["display_only"] is True
        devs = [x for x in d["devices"] if "t8062-dev-" in (x.get("device_name") or "")]
        by_dev = {x["device_name"]: x for x in devs}
        assert len(by_dev) == 2, by_dev
        dev_a = by_dev["t8062-dev-a"]
        assert dev_a["source_count"] == 2
        assert len({s["credential_id"] for s in dev_a["sources"]}) == 2
        assert len(dev_a["runtimes"]) == 1
        primary = dev_a["runtimes"][0]
        assert primary["id"] == r1
        assert len(primary["sources"]) == 2
        assert {s["id"] for s in primary["sources"]} == {r1, r2}
        assert len(by_dev["t8062-dev-b"]["runtimes"]) == 1
        assert by_dev["t8062-dev-b"]["runtimes"][0]["id"] == r3

        out = get_agent_runtimes(user=_user(), q="t8062")
        assert out["dedupe_scope"] == "display_only" and out["display_only"] is True
        rows = [x for x in out["runtimes"] if "t8062-hermes" in (x.get("name") or "")]
        assert out["total"] == 2
        assert len(rows) == 2
        merged = next(x for x in rows if x["id"] == r1)
        assert len(merged["sources"]) == 2
        assert merged["duplicate_count"] == 2
        assert merged["dedupe_scope"] == "display_only" and merged["display_only"] is True
    finally:
        _clean()


def test_archive_filter_and_disabled_scope_reconcile_across_endpoints(monkeypatch):
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _clean()
    try:
        c1 = _cred("t8062-arch", "t8062-arch-dev")
        r_online = _runtime(c1, "t8062-hermes")
        _runtime(c1, "t8062-codex", status="offline",
                 last_seen=_ts(timedelta(hours=2)),
                 detached=_ts(timedelta(hours=1)))
        c2 = _cred("t8062-disabled", "t8062-disabled-dev", status="disabled")
        _runtime(c2, "t8062-opencode")

        d = get_runtime_devices(user=_user(), q="t8062", page=1, page_size=100)
        d_engines = [(rt["id"], rt.get("sources")) for dev in d["devices"]
                     for rt in dev.get("runtimes", [])]
        r = get_agent_runtimes(user=_user(), q="t8062")
        a_ids = [rt["id"] for rt in r["runtimes"]]
        assert [x[0] for x in d_engines] == [r_online] == a_ids
        assert d["total"] == r["total"] == 1
        assert d["health_stats"]["online"] == r["health_stats"]["online"] == 1
        assert d["health_stats"]["total"] == r["health_stats"]["total"] == 1
        assert r["archived_total"] == 1
        assert d["archive_policy"]["suggested_after_seconds"] == 28800
        assert "retention_days" not in r["archive_policy"]
        assert d["archive_policy"] == r["archive_policy"]

        r_all = get_agent_runtimes(user=_user(), q="t8062", include_archived=1)
        assert len(r_all["runtimes"]) == 2
        d_all = get_runtime_devices(user=_user(), q="t8062", page=1, page_size=100,
                                    include_archived=1)
        assert sum(len(dev.get("runtimes", [])) for dev in d_all["devices"]) == 2
    finally:
        _clean()


def test_soft_archive_threshold_and_heartbeat_recovers(monkeypatch):
    from src.domains.runtime.engine.engine_select import _detach_dead_engine_bindings
    from src.domains.runtime.routes import runtime as rr
    _clean()
    monkeypatch.setenv("ENGINE_DETACH_AFTER_SECONDS", "60")
    try:
        cid = _cred("t8062-zombie", "t8062-zombie-dev")
        rid = _runtime(cid, "t8062-hermes", status="online", healthy=1,
                       last_seen=_ts(timedelta(hours=2)))
        out = _detach_dead_engine_bindings()
        assert out["detached"] >= 1
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, detached_from_scenes_at FROM agent_runtimes WHERE id=?",
                      (rid,))
            status, detached = c.fetchone()
        assert status == "offline" and detached

        class _Client:
            host = "192.0.2.10"

        class _Req:
            client = _Client()
            headers = {}

        body = rr.HeartbeatBody(runtime_ids=[rid])
        rr._heartbeat_impl(body, _Req(), cid)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, detached_from_scenes_at FROM agent_runtimes WHERE id=?",
                      (rid,))
            status2, detached2 = c.fetchone()
        assert status2 == "online" and not detached2
    finally:
        _clean()


def test_template_bound_engine_summary_fields():
    from src.domains.mgmt.sandbox_template_model import apply_template_model
    row = {
        "source_status": "ready",
        "review_status": "published",
        "probe_status": "ok",
        "enabled": 1,
        "engines": '["hermes","codex"]',
        "bound_engines": [
            {"engine": "hermes", "engine_name": "hermes",
             "source_device": "dev-a", "source_credential": "cred-a",
             "effective": True, "probe_status": "ok", "state": "effective"},
            {"engine": "codex", "engine_name": "codex",
             "source_device": "dev-b", "source_credential": "cred-b",
             "effective": False, "probe_status": "ok", "state": "offline"},
        ],
    }
    out = apply_template_model(row)
    assert out["engine_count"] == 2
    assert len(out["bound_engines"]) == 2
    assert out["bound_engines"][0]["source_device"] == "dev-a"
    assert out["bound_engines"][1]["effective"] is False
    assert apply_template_model({**row, "engines": "[]", "bound_engines": []})["engine_count"] == 0


def test_template_list_route_returns_bound_engine_summary():
    from src.domains.mgmt.routes import settings as st
    from src.kernel.sandbox_uid import new_row_uid
    import uuid
    _clean()
    token = f"rta_t8062_{uuid.uuid4().hex}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, cred_type, platform, status, "
            "scope, owner_name, device_name, credential_uid, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), "t8062-tpl-cred", "sandbox",
             "cubesandbox", "active", "user", "t8062", "t8062-dev", str(uuid.uuid4()), _ts()))
        cid = int(c.lastrowid)
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, cred_type, platform, status, "
            "scope, owner_name, device_name, credential_uid, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hashlib.sha256(f"{token}-other".encode()).hexdigest(), "t8062-other-cred", "worker",
             "", "active", "user", "other-user", "t8062-other-dev", str(uuid.uuid4()), _ts()))
        other_cid = int(c.lastrowid)
        pid = f"t8062-p-{uuid.uuid4().hex[:8]}"
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config (id, name, platform, endpoint, "
            "api_key_enc, extra_config, enabled, max_sandboxes, runtime_credential_id, "
            "provider_uid, template_governance, created_at, updated_at, updated_by, "
            "validation_status, validation_error, validated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "t8062-prov", "cubesandbox", "https://cube.test", "enc:key", "{}", 1,
             10, cid, str(uuid.uuid4()), "review", _ts(), _ts(), "tester", "", "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers (provider_id, credential_id, role, "
            "created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, cid, "primary", "tester", _ts()))
        tpl_db = new_row_uid()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, "
            "enabled, source, review_status, visibility, probe_status, source_status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tpl_db, "t8062-tpl", pid, "ref-t8062", 1, "worker-scan", "published", "user",
             "ok", "ready", _ts(), _ts()))
        c.execute(
            "INSERT INTO grape_t_engine_template_binding (id, provider_id, engine_type, "
            "template_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (new_row_uid(), pid, "hermes", tpl_db, "detected", _ts(), _ts()))
        db.commit()
        _runtime(cid, "hermes", last_seen=_ts(timedelta(seconds=2)))
        _runtime(other_cid, "hermes", last_seen=_ts(timedelta(seconds=1)))

    class _Req:
        headers = {"authorization": f"Bearer {token}"}
        query_params = {}

    try:
        out = st.list_sandbox_templates(_Req(), provider_id=pid, runtime=1, page_size=0)
        tpl = next(r for r in out["templates"] if r["template_id"] == "ref-t8062")
        assert tpl["engine_count"] == 1
        be = tpl["bound_engines"][0]
        assert be["engine"] == "hermes"
        assert be["source_device"] == "t8062-dev"
        assert be["source_credential"] == "t8062-tpl-cred"
        assert be["effective"] is True
        assert be["template_probe_status"] == "ok"
        assert be["state"] == "effective"
        assert be["source_credential"] != "t8062-other-cred"
        assert be["source_device"] != "t8062-other-dev"
    finally:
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
            c.execute("DELETE FROM agent_runtimes WHERE credential_id IN (?,?)", (cid, other_cid))
            c.execute("DELETE FROM runtime_credentials WHERE id IN (?,?)", (cid, other_cid))
            db.commit()


def test_duplicate_worker_credential_reuse_and_merge():
    from src.domains.runtime import public as rt_pub
    _clean()
    try:
        hostname = "t8062-host"
        out1 = rt_pub.register_device_credential_any(hostname, "sha-1", "192.0.2.11")
        out2 = rt_pub.register_device_credential_any(hostname, "sha-2", "192.0.2.12")
        assert out1["action"] == "inserted"
        assert out2["action"] == "exists" and out2["id"] == out1["id"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=? AND status='active'",
                      (hostname,))
            assert int(c.fetchone()[0]) == 1
            c.execute("UPDATE runtime_credentials SET status='disabled' WHERE id=?", (out1["id"],))
            db.commit()
        out3 = rt_pub.register_device_credential_any(hostname, "sha-3", "192.0.2.13")
        assert out3["action"] == "inactive" and out3["id"] == out1["id"]
        assert out3["status"] == "disabled"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, token_hash FROM runtime_credentials WHERE id=?",
                      (out1["id"],))
            status_after, hash_after = c.fetchone()
            assert status_after == "disabled"
            assert hash_after == "sha-1"

        dup = _cred("t8062-dup", "t8062-shared-dev")
        keeper = _cred("t8062-keep", "t8062-shared-dev")
        rid = _runtime(dup, "t8062-hermes")
        _runtime(keeper, "t8062-codex")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_runtime_credential_repos (id, credential_id, repo_key, seq, "
                "created_at) VALUES (?,?,?,?,?)",
                (f"t8062-link-{dup}", dup, "gitcode:grape-dev/grape", 0, _ts()))
            db.commit()
        sandbox = _cred("t8062-sb", "t8062-shared-dev", cred_type="sandbox")
        _runtime(sandbox, "t8062-sbox")

        dry = rt_pub.merge_duplicate_worker_credentials(dry_run=True)
        grp = next(g for g in dry["groups"] if g["device_name"] == "t8062-shared-dev")
        assert grp["keeper"] == keeper
        assert grp["dropped"] == [dup]
        res = rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        assert res["duplicate_groups"] >= 1
        assert res["deleted_credentials"] == 1
        assert res["deleted_repo_links"] == 1
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id, scope, owner_id FROM agent_runtimes WHERE id=?",
                      (rid,))
            kept_row = c.fetchone()
            assert kept_row[0] == keeper
            assert kept_row[1] == "global" and kept_row[2] == ""
            c.execute("SELECT repo_key FROM grape_t_runtime_credential_repos "
                      "WHERE credential_id=?", (keeper,))
            assert c.fetchone() == ("gitcode:grape-dev/grape",)
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (dup,))
            assert c.fetchone() is None
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (sandbox,))
            assert c.fetchone() == ("active",)
            c.execute("SELECT detail FROM audit_logs WHERE event_type='runtime_credentials_merged' "
                      "AND detail LIKE ? ORDER BY seq DESC LIMIT 1", ("%t8062-shared-dev%",))
            audit_row = c.fetchone()
            assert audit_row
            detail = json.loads(audit_row[0])
            assert detail["keeper_uid"] == "uid-t8062-keep"
            assert detail["dropped_uids"] == ["uid-t8062-dup"]
            assert "keeper" not in detail and "dropped" not in detail
    finally:
        _clean()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE credential_id IN "
                      "(SELECT id FROM runtime_credentials WHERE name='t8062-host')")
            c.execute("DELETE FROM runtime_credentials WHERE name='t8062-host'")
            db.commit()


def test_merge_duplicate_worker_credentials_owner_id_semantics():
    from src.domains.runtime import public as rt_pub
    _clean()
    acct_id = "t8062-account-1"
    uname = "t8062-merge-user"
    try:
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR REPLACE INTO grape_accounts (id, username) VALUES (?,?)",
                      (acct_id, uname))
            db.commit()
        g_dup = _cred("t8062-g-dup", "t8062-g-dev", scope="global")
        g_keep = _cred("t8062-g-keep", "t8062-g-dev", scope="global")
        g_rid = _runtime(g_dup, "t8062-hermes-g")
        _runtime(g_keep, "t8062-codex-g")
        _runtime(g_keep, "t8062-opencode-g")
        u_dup = _cred("t8062-u-dup", "t8062-u-dev", scope="user", owner=uname)
        u_keep = _cred("t8062-u-keep", "t8062-u-dev", scope="user", owner=uname)
        u_rid = _runtime(u_dup, "t8062-hermes-u")
        _runtime(u_keep, "t8062-codex-u")
        _runtime(u_keep, "t8062-opencode-u")

        res = rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        assert res["duplicate_groups"] >= 2
        assert res["deleted_credentials"] >= 2
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id, scope, owner_id FROM agent_runtimes WHERE id=?",
                      (g_rid,))
            grow = c.fetchone()
            assert (int(grow[0]), grow[1], grow[2]) == (g_keep, "global", "")
            c.execute("SELECT credential_id, scope, owner_id FROM agent_runtimes WHERE id=?",
                      (u_rid,))
            urow = c.fetchone()
            assert (int(urow[0]), urow[1], str(urow[2])) == (u_keep, "user", acct_id)
    finally:
        _clean()


def test_purge_terminal_sandboxes_covers_expired_kill_failed():
    from src.domains.runtime.public import admin_purge_terminal_sandboxes
    _clean()
    old = _ts(timedelta(days=10))
    fresh = _ts(timedelta(hours=1))
    try:
        with db_lock:
            c = db.cursor()
            for rid, state, stamp in (
                    ("t8062-kf-old", "kill_failed", old),
                    ("t8062-kf-fresh", "kill_failed", fresh),
                    ("t8062-killed-old", "killed", old),
                    ("t8062-running-old", "running", old)):
                c.execute(
                    "INSERT INTO grape_t_cloud_sandboxes (id, issue_id, repo_key, sandbox_id, "
                    "provider, provider_id, state, task_id, last_refresh_at, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (rid, "8062", "gitcode:grape-dev/grape", rid, "cubesandbox", "p8062",
                     state, rid, stamp, stamp))
            db.commit()
        deleted = admin_purge_terminal_sandboxes(retention_days=7)
        assert deleted >= 2
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id FROM grape_t_cloud_sandboxes WHERE id LIKE 't8062-%' ORDER BY id")
            left = {r[0] for r in c.fetchall()}
            c.execute("SELECT detail FROM audit_logs WHERE event_type='sandbox_ledger_purged' "
                      "AND detail LIKE ? ORDER BY seq DESC LIMIT 1", ("%t8062-killed-old%",))
            audit_row = c.fetchone()
        assert "t8062-kf-old" not in left
        assert "t8062-killed-old" not in left
        assert "t8062-kf-fresh" in left
        assert "t8062-running-old" in left
        assert audit_row
        detail = json.loads(audit_row[0])
        assert detail["providers"].get("cubesandbox", 0) >= 2
        assert any(x["id"] == "t8062-killed-old" for x in detail["samples"])
    finally:
        _clean()


def test_dedupe_is_display_only_and_preserves_references():
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _clean()
    try:
        c1 = _cred("t8062-ref-c1", "t8062-ref-dev", last_seen=_ts(timedelta(seconds=2)))
        c2 = _cred("t8062-ref-c2", "t8062-ref-dev", last_seen=_ts(timedelta(hours=2)))
        r1 = _runtime(c1, "t8062-ref-engine", status="online",
                      last_seen=_ts(timedelta(seconds=2)))
        r2 = _runtime(c2, "t8062-ref-engine", status="offline",
                      last_seen=_ts(timedelta(hours=2)))
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, "
                "agent_type) VALUES (?,?,?,?,?,?)",
                ("t8062-task-ref", f"t8062-sess-{r2}", r2, "do work",
                 "gitcode:grape-dev/grape", "coding"))
            db.commit()

        get_runtime_devices(user=_user(), q="t8062-ref", page=1, page_size=100)
        out = get_agent_runtimes(user=_user(), q="t8062-ref")
        rows = [x for x in out["runtimes"] if x.get("name") == "t8062-ref-engine"]
        assert len(rows) == 1
        merged = rows[0]
        assert merged["id"] == r1
        assert r2 in merged["merged_from_ids"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, credential_id, detached_from_scenes_at "
                      "FROM agent_runtimes WHERE id IN (?,?) ORDER BY id", (r1, r2))
            live = {int(row[0]): (int(row[1]), row[2]) for row in c.fetchall()}
            assert live[r1][0] == c1 and not live[r1][1]
            assert live[r2][0] == c2 and not live[r2][1]
            c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", ("t8062-task-ref",))
            assert int(c.fetchone()[0]) == r2
    finally:
        _clean()


def test_merge_aborts_when_provider_refs_unavailable(monkeypatch):
    from src.domains.runtime import public as rt_pub
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    try:
        dup = _cred("t8062-fail-dup", "t8062-fail-dev")
        keeper = _cred("t8062-fail-keep", "t8062-fail-dev")
        rid = _runtime(dup, "t8062-fail-engine")

        def _boom(*_args, **_kwargs):
            raise RuntimeError("provider refs unavailable")

        monkeypatch.setattr(mgmt_pub, "sandbox_provider_ids_all", _boom)
        with pytest.raises(RuntimeError):
            rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (rid,))
            assert int(c.fetchone()[0]) == dup
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id IN (?,?)",
                      (dup, keeper))
            assert int(c.fetchone()[0]) == 2
    finally:
        _clean()


def test_new_raw_sql_translates_for_sqlite_and_mysql():
    from src.kernel.mysql_compat import translate_sql
    from src.domains.runtime.public import named_query_sql
    from src.domains.mgmt.routes import settings as st
    named = (
        "runtime_credential_device_any_row",
        "runtime_credential_register_device",
        "runtime_credentials_worker_active",
        "runtime_counts_by_credential",
        "runtime_credential_merge_reassign",
        "runtime_credential_merge_drop_links",
        "runtime_credential_merge_drop_worker",
        "sandbox_mark_expired_kill_failed_lost",
        "sandbox_purge_terminal",
        "sandbox_expired_terminal_by_provider",
        "sandbox_expired_terminal_samples",
    )
    sqls = [named_query_sql(n) for n in named]
    sqls.extend([
        st._tpl_provider_creds_sql(2),
        st._tpl_provider_cfg_creds_sql(2),
        st._tpl_binding_rows_sql(2),
    ])
    for sql in sqls:
        translated = translate_sql(sql)
        assert "?" not in translated
        assert translated.count("%s") == sql.count("?")
        upper = translated.upper()
        assert "INSERT OR " not in upper
        assert "DATETIME('NOW')" not in upper
    assert "CASE WHEN" in named_query_sql("runtime_credential_device_any_row").upper()
    assert "COALESCE" in named_query_sql("sandbox_purge_terminal").upper()
    assert "NULLIF" in named_query_sql("sandbox_purge_terminal").upper()


def test_device_and_engine_dedupe_agree_on_runtime_info():
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _clean()
    try:
        c1 = _cred("t8062-info-c1", "t8062-info-dev", last_seen=_ts(timedelta(seconds=3)))
        c2 = _cred("t8062-info-c2", "t8062-info-dev", last_seen=_ts(timedelta(seconds=2)))
        r1 = _runtime(c1, "t8062-info-engine")
        r2 = _runtime(c2, "t8062-info-engine")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET runtime_info=? WHERE id=?",
                      (json.dumps({"engine_type": "codex"}), r1))
            c.execute("UPDATE agent_runtimes SET runtime_info=? WHERE id=?",
                      (json.dumps({"engine_type": "codex"}), r2))
            db.commit()
        d = get_runtime_devices(user=_user(), q="t8062-info", page=1, page_size=100)
        dev = next(x for x in d["devices"]
                   if x.get("device_name") == "t8062-info-dev")
        assert len(dev["runtimes"]) == 1
        assert dev["runtimes"][0]["runtime_info"] == json.dumps({"engine_type": "codex"})
        out = get_agent_runtimes(user=_user(), q="t8062-info")
        rows = [x for x in out["runtimes"] if x.get("name") == "t8062-info-engine"]
        assert len(rows) == 1 and rows[0]["duplicate_count"] == 2
    finally:
        _clean()


def test_merge_owner_resolution_fails_closed_and_does_not_swallow_programming_errors(monkeypatch):
    from src.domains.runtime import public as rt_pub
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    try:
        dup = _cred("t8062-own-dup", "t8062-own-dev", scope="user", owner="")
        keeper = _cred("t8062-own-keep", "t8062-own-dev", scope="user", owner="",
                       owner_id="")
        rid = _runtime(dup, "t8062-own-engine")
        res = rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        grp = next(g for g in res["groups"] if g["device_name"] == "t8062-own-dev")
        assert grp.get("skipped") == "owner_unresolved"
        assert res["deleted_credentials"] == 0
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (rid,))
            assert int(c.fetchone()[0]) == dup
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id IN (?,?)",
                      (dup, keeper))
            assert int(c.fetchone()[0]) == 2

        def _programming_error(*_args, **_kwargs):
            raise ValueError("bad owner resolver input")

        monkeypatch.setattr(mgmt_pub, "account_id_by_username_first_any",
                            _programming_error)
        dup2 = _cred("t8062-own2-dup", "t8062-own2-dev", scope="user",
                     owner="t8062-own2-missing")
        _cred("t8062-own2-keep", "t8062-own2-dev", scope="user",
              owner="t8062-own2-missing")
        with pytest.raises(ValueError):
            rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (dup2,))
            assert c.fetchone() == ("active",)
    finally:
        _clean()


def test_merge_aborts_on_unrepointable_runtime_conflict_or_external_ref(monkeypatch):
    from src.domains.runtime import public as rt_pub
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    try:
        dup = _cred("t8062-conf-dup", "t8062-conf-dev")
        keeper = _cred("t8062-conf-keep", "t8062-conf-dev")
        rid = _runtime(dup, "t8062-conf-engine")
        _runtime(keeper, "t8062-conf-engine")
        with pytest.raises(RuntimeError):
            rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (rid,))
            assert int(c.fetchone()[0]) == dup
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id IN (?,?)",
                      (dup, keeper))
            assert int(c.fetchone()[0]) == 2

        _clean()
        dup2 = _cred("t8062-ext-dup", "t8062-ext-dev")
        keeper2 = _cred("t8062-ext-keep", "t8062-ext-dev")
        _runtime(dup2, "t8062-ext-engine")
        _runtime(keeper2, "t8062-ext-other")
        monkeypatch.setattr(mgmt_pub, "runtime_credential_external_references",
                            lambda ids: {"install_hosts": [int(ids[0])],
                                         "install_records": []})
        with pytest.raises(RuntimeError):
            rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (dup2,))
            assert c.fetchone() == ("active",)
    finally:
        _clean()


def test_merge_skips_group_referenced_by_provider_worker(monkeypatch):
    from src.domains.runtime import public as rt_pub
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    try:
        dup = _cred("t8062-pw-dup", "t8062-pw-dev")
        keeper = _cred("t8062-pw-keep", "t8062-pw-dev")
        _runtime(dup, "t8062-pw-engine")
        _runtime(keeper, "t8062-pw-other")
        monkeypatch.setattr(mgmt_pub, "sandbox_provider_worker_credential_ids",
                            lambda _pids: [dup])
        res = rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        grp = next(g for g in res["groups"] if g["device_name"] == "t8062-pw-dev")
        assert grp.get("skipped") == "sandbox_provider_ref"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (dup,))
            assert c.fetchone() == ("active",)
    finally:
        _clean()


def test_archive_skips_referenced_runtime_and_reference_query_failure(monkeypatch):
    import sqlite3
    from src.domains.runtime.engine.engine_select import soft_archive_zombie_runtime
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    try:
        cid = _cred("t8062-arc-ref", "t8062-arc-dev")
        rid = _runtime(cid, "t8062-arc-engine")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, "
                "agent_type, status) VALUES (?,?,?,?,?,?,?)",
                ("t8062-arc-task", f"t8062-arc-sess-{rid}", rid, "work",
                 "gitcode:grape-dev/grape", "coding", "running"))
            db.commit()
            assert soft_archive_zombie_runtime(c, rid, "t8062-arc-engine") is False
            c.execute("SELECT detached_from_scenes_at FROM agent_runtimes WHERE id=?", (rid,))
            assert not c.fetchone()[0]
            c.execute("UPDATE agent_tasks SET status='completed' WHERE id=?", ("t8062-arc-task",))
            db.commit()
            c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?",
                      ("T8062-ARC-UID", rid))
            c.execute(
                "INSERT INTO autopilot_tasks (name, repo_key, agent_type, instruction, "
                "engine_runtime_ids, engine_runtime_uids, enabled) VALUES (?,?,?,?,?,?,?)",
                ("t8062-arc-task-row", "gitcode:grape-dev/grape", "coding", "work",
                 "[]", json.dumps(["t8062-arc-uid"]), 1))
            db.commit()
            assert soft_archive_zombie_runtime(c, rid, "t8062-arc-engine") is False
            c.execute("UPDATE autopilot_tasks SET enabled=0 WHERE name=?",
                      ("t8062-arc-task-row",))
            c.execute(
                "INSERT INTO autopilot_tasks (name, repo_key, agent_type, instruction, "
                "engine_runtime_ids, engine_runtime_uids, enabled) VALUES (?,?,?,?,?,?,?)",
                ("t8062-arc-bad-row", "gitcode:grape-dev/grape", "coding", "work",
                 "[]", "{bad", 1))
            db.commit()
            assert soft_archive_zombie_runtime(c, rid, "t8062-arc-engine") is False
            c.execute("DELETE FROM autopilot_tasks WHERE name=?", ("t8062-arc-bad-row",))
            db.commit()
            assert soft_archive_zombie_runtime(c, rid, "t8062-arc-engine") is True
            c.execute("SELECT detached_from_scenes_at FROM agent_runtimes WHERE id=?", (rid,))
            assert c.fetchone()[0]
            c.execute("UPDATE agent_runtimes SET detached_from_scenes_at='' WHERE id=?", (rid,))
            db.commit()

            def _boom():
                raise sqlite3.OperationalError("scene query failed")

            monkeypatch.setattr(mgmt_pub, "list_active_scene_bindings", _boom)
            assert soft_archive_zombie_runtime(c, rid, "t8062-arc-engine") is False
            c.execute("SELECT detached_from_scenes_at FROM agent_runtimes WHERE id=?", (rid,))
            assert not c.fetchone()[0]
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM autopilot_tasks WHERE name LIKE 't8062-%'")
            db.commit()
        _clean()


def test_detach_dead_engine_bindings_skips_autopilot_uid_reference(monkeypatch):
    from src.domains.runtime.engine.engine_select import _detach_dead_engine_bindings
    _clean()
    monkeypatch.setenv("ENGINE_DETACH_AFTER_SECONDS", "60")
    try:
        cid = _cred("t8062-barc-ref", "t8062-barc-dev")
        rid = _runtime(cid, "t8062-barc-engine", status="offline",
                       last_seen=_ts(timedelta(hours=2)))
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?",
                      ("t8062-barc-uid", rid))
            c.execute(
                "INSERT INTO autopilot_tasks (name, repo_key, agent_type, instruction, "
                "engine_runtime_ids, engine_runtime_uids, enabled) VALUES (?,?,?,?,?,?,?)",
                ("t8062-barc-task", "gitcode:grape-dev/grape", "coding", "work",
                 "[]", json.dumps(["t8062-barc-uid"]), 1))
            db.commit()
        _detach_dead_engine_bindings()
        with db_lock:
            c = db.cursor()
            c.execute("SELECT detached_from_scenes_at FROM agent_runtimes WHERE id=?", (rid,))
            assert not c.fetchone()[0]
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM autopilot_tasks WHERE name LIKE 't8062-%'")
            db.commit()
        _clean()


def test_merge_owner_lookup_db_error_falls_back_to_valid_owner_id(monkeypatch):
    import sqlite3
    from src.domains.runtime import public as rt_pub
    from src.domains.mgmt import public as mgmt_pub
    _clean()
    acct_id = "t8062-fb-acc"
    uname = "t8062-fb-user"
    try:
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR REPLACE INTO grape_accounts (id, username) VALUES (?,?)",
                      (acct_id, uname))
            db.commit()
        dup = _cred("t8062-fb-dup", "t8062-fb-dev", scope="user", owner=uname,
                    owner_id=acct_id)
        keeper = _cred("t8062-fb-keep", "t8062-fb-dev", scope="user", owner=uname,
                       owner_id=acct_id)
        rid = _runtime(dup, "t8062-fb-engine")
        _runtime(keeper, "t8062-fb-other-1")
        _runtime(keeper, "t8062-fb-other-2")

        def _db_error(*_args, **_kwargs):
            raise sqlite3.OperationalError("lookup unavailable")

        monkeypatch.setattr(mgmt_pub, "account_id_by_username_first_any", _db_error)
        res = rt_pub.merge_duplicate_worker_credentials(dry_run=False)
        assert res["deleted_credentials"] >= 1
        with db_lock:
            c = db.cursor()
            c.execute("SELECT credential_id, owner_id FROM agent_runtimes WHERE id=?", (rid,))
            row = c.fetchone()
            assert int(row[0]) == keeper
            assert str(row[1]) == acct_id
    finally:
        _clean()
