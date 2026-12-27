from __future__ import annotations

import pathlib

import base64
import json
import os
import uuid
from datetime import datetime, timezone

import pytest

import re

import threading

import time

from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

from contextlib import nullcontext

from src.domains.mgmt import credential_source as cs

from src.domains.mgmt import provider_validation as pv


os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VUE = os.path.join(ROOT, "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue")
LOCALES = os.path.join(ROOT, "src/api/frontend/shell/locales")


def _gw(lang):
    with open(os.path.join(LOCALES, lang, "admin.json"), encoding="utf-8") as f:
        return json.load(f)["global_workers"]


@pytest.fixture()
def env():
    from src.kernel.session_manager import db, db_lock

    pid = f"pv-{uuid.uuid4().hex[:12]}"
    cred_id = int(uuid.uuid4().int % 100000) + 900000

    def _insert_provider(validation_status="pending", enabled=1, max_sb=10):
        with db_lock:
            c = db.cursor()
            now = datetime.now(timezone.utc).isoformat()
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_config "
                "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
                "created_at, updated_at, updated_by, validation_status, validation_error, "
                "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, "pv-test", "devbox", "https://devbox.test", "enc:test-key",
                 json.dumps({"relay_key_id": "rk-test", "relay_key_name": "dbx-test"}),
                 enabled, max_sb, cred_id, str(uuid.uuid4()), "review", now, now,
                 "tester", validation_status, "", ""))
            c.execute(
                "INSERT INTO runtime_credentials "
                "(token_hash, name, cred_type, platform, status, owner_name, credential_uid) "
                "VALUES (?,?,?,?,?,?,?)",
                (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:8]}", "sandbox",
                 "devbox", "active", "pv-owner", str(uuid.uuid4())))
            cid = int(c.lastrowid)
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_workers "
                "(provider_id, credential_id, role, created_by, created_at) "
                "VALUES (?,?,?,?,?)", (pid, cid, "primary", "tester", now))
            c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=? "
                      "WHERE id=?", (cid, pid))
            db.commit()
        return cid

    cid = _insert_provider()
    try:
        yield {"pid": pid, "cid": cid, "insert": _insert_provider}
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
            db.commit()


def _provider(pid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status, validation_error, enabled, validated_at "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        return c.fetchone()


def _audit(event_type, pid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM audit_logs WHERE event_type=? AND detail LIKE ?",
                  (event_type, f"%{pid}%"))
        return int(c.fetchone()[0] or 0)


def _claim(pid, cid, capabilities, worker_version="v-test", name="w-test"):
    from src.domains.mgmt.public import claim_sandbox_probe_job
    return claim_sandbox_probe_job(
        [pid], worker_name=name, worker_version=worker_version,
        credential_id=cid, capabilities=capabilities, limit=1)


def test_worker_ok_marks_valid_and_enables(env):
    from src.domains.mgmt.public import enqueue_sandbox_worker_job, report_sandbox_probe_job
    pid, cid = env["pid"], env["cid"]
    jid = enqueue_sandbox_worker_job(pid, "validate_cred", created_by="tester",
                                     payload={"provider_id": pid, "credential_id": cid})
    jobs = _claim(pid, cid, {"job_types": ["validate_cred"]})
    assert [j["job_id"] for j in jobs] == [jid]
    rep = report_sandbox_probe_job(
        jid, worker_name="w-test", status="succeeded", credential_id=cid,
        result={"status": "ok", "templates": 2})
    assert rep["status"] == "succeeded"
    assert (rep.get("result") or {}).get("validation", {}).get("status") == "valid"
    row = _provider(pid)
    assert row[0] == "valid" and int(row[2]) == 1 and row[3]
    assert _audit("sandbox_credential_validated", pid) == 1


def test_worker_invalid_marks_invalid_disabled_and_retains_key(env, monkeypatch):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import enqueue_sandbox_worker_job, report_sandbox_probe_job
    pid, cid = env["pid"], env["cid"]
    calls = []
    monkeypatch.setitem(
        pv._CLEANUP_HANDLERS, "devbox",
        lambda credential_id, *, reclaim: calls.append(reclaim) or {"status": "retained"})
    jid = enqueue_sandbox_worker_job(pid, "validate_cred", created_by="tester",
                                     payload={"provider_id": pid, "credential_id": cid})
    _claim(pid, cid, {"job_types": ["validate_cred"]})
    rep = report_sandbox_probe_job(
        jid, worker_name="w-test", status="succeeded", credential_id=cid,
        result={"status": "invalid", "error": "401 Unauthorized"})
    assert rep["status"] == "succeeded"
    _val = (rep.get("result") or {}).get("validation") or {}
    assert _val.get("status") == "invalid"
    assert _val.get("relay_key_retained") is True
    row = _provider(pid)
    assert row[0] == "invalid"
    assert int(row[2]) == 1, "validation result must not touch enabled"
    assert "401" in row[1]
    assert True not in calls, "invalid 默认不得执行回收（只做 reclaim=False 探测）"
    assert _audit("sandbox_credential_validation_failed", pid) == 1


def test_no_worker_keeps_pending_and_business_job_unclaimed(env):
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    pid, cid = env["pid"], env["cid"]
    _scan = enqueue_sandbox_worker_job(pid, "scan", created_by="tester")
    _val = enqueue_sandbox_worker_job(pid, "validate_cred", created_by="tester",
                                      payload={"provider_id": pid, "credential_id": cid})
    row = _provider(pid)
    assert row[0] == "pending" and int(row[2]) == 1
    assert _claim(pid, cid, None, worker_version="") == []
    jobs = _claim(pid, cid, {"job_types": ["scan", "validate_cred"]})
    assert [j["job_type"] for j in jobs] == ["validate_cred"]
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (_scan,))
        assert c.fetchone()[0] == "queued"


def test_pending_and_invalid_provider_block_task_claim(env):
    from src.domains.runtime.engine import sandbox_capacity as sc
    pid = env["pid"]
    info = json.dumps({"provider_id": pid, "platform": "devbox"})
    blocked, detail = sc.claim_capacity_block(0, "cloud", info)
    assert blocked and "credential_validation=pending" in detail, detail

    from src.domains.mgmt import provider_validation as pv
    pv.apply_result(pid, ok=False, error="401", source="test")
    blocked, detail = sc.claim_capacity_block(0, "cloud", info)
    assert blocked and "credential_validation=invalid" in detail, detail

    pv.apply_result(pid, ok=True, source="test")
    blocked, detail = sc.claim_capacity_block(0, "cloud", info)
    assert not blocked, detail
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET max_sandboxes=10, enabled=1 "
                  "WHERE id=?", (pid,))
        db.commit()


def test_repeat_report_and_apply_are_idempotent(env):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import enqueue_sandbox_worker_job, report_sandbox_probe_job
    pid, cid = env["pid"], env["cid"]
    jid = enqueue_sandbox_worker_job(pid, "validate_cred", created_by="tester",
                                     payload={"provider_id": pid, "credential_id": cid})
    _claim(pid, cid, {"job_types": ["validate_cred"]})
    first = report_sandbox_probe_job(jid, worker_name="w-test", status="succeeded",
                                     credential_id=cid, result={"status": "invalid",
                                                                "error": "403"})
    second = report_sandbox_probe_job(jid, worker_name="w-test", status="succeeded",
                                      credential_id=cid, result={"status": "invalid",
                                                                 "error": "403"})
    assert first["status"] == "succeeded"
    assert second.get("idempotent") is True
    applied = pv.apply_result(pid, ok=False, error="403", source="test")
    assert applied.get("idempotent") is True and applied.get("applied") is False
    assert _audit("sandbox_credential_validation_failed", pid) == 1
    row = _provider(pid)
    assert row[0] == "invalid"


def test_validate_job_requires_capability_and_version():
    from src.kernel.worker_job_contract import declared_job_types
    allowed, reason = declared_job_types({"job_types": ["validate_cred"]}, "")
    assert "validate_cred" not in allowed and reason == "WORKER_CAPABILITY_REQUIRES_VERSION"
    allowed, reason = declared_job_types({"job_types": ["validate_cred"]}, "pkg-1")
    assert allowed == ["validate_cred"] and reason == ""


def test_queue_validating_is_derived_only_while_running(env):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    pid, cid = env["pid"], env["cid"]
    jid = enqueue_sandbox_worker_job(pid, "validate_cred", created_by="tester",
                                     payload={"provider_id": pid, "credential_id": cid})
    st = pv.read_states([pid])[pid]
    assert st["validation_status"] == "pending" and st["validation_job_active"] is False
    _claim(pid, cid, {"job_types": ["validate_cred"]})
    st = pv.read_states([pid])[pid]
    assert st["validation_status"] == "validating" and st["validation_job_active"] is True
    assert st["effective_state"] == "blocked_pending_validation"


def test_provider_config_delivery_includes_pending():
    src = open(os.path.join(ROOT, "src/domains/mgmt/public/__init__.py"),
               encoding="utf-8").read()
    seg = src.split("def sandbox_providers_by_credential(", 1)[1].split("def usernames_by_ids", 1)[0]
    assert "enabled=1 OR COALESCE(validation_status,'')='pending'" in seg


def test_ui_badges_and_i18n_guard():
    gw_dir = os.path.join(
        ROOT, "src/api/frontend/app/src/views/components/AdminGlobalWorkers")
    src = (open(VUE, encoding="utf-8").read() + "\n"
           + open(os.path.join(gw_dir, "display.js"), encoding="utf-8").read() + "\n"
           + open(os.path.join(gw_dir, "global-workers.css"), encoding="utf-8").read())
    ui_zh = json.dumps(_gw("zh"), ensure_ascii=False)
    ui_en = json.dumps(_gw("en"), ensure_ascii=False)
    assert "function validationState(" in src
    assert "function validationChipVisible(" in src
    assert "function validationLabel(" in src and "function validationTitle(" in src
    assert "gw-val-chip" in src and "is-blocked_pending_validation" in src
    assert "is-blocked_invalid_credential" in src
    _comp = pathlib.Path(os.path.join(
        ROOT, "src/api/frontend/app/src/views/components"))
    _all = src + "".join(
        f.read_text(encoding="utf-8") for f in _comp.rglob("*.vue"))
    assert _all.count("validationChipVisible(") >= 2
    assert "待校验" in ui_zh
    assert "校验失败" in ui_zh
    assert "Validation pending" in ui_en
    assert "Validation failed" in ui_en
    assert "validation_invalid_tip" in ui_zh and "validation_pending_tip" in ui_zh
    assert "validation_invalid_tip" in ui_en and "validation_pending_tip" in ui_en
    for token in ("--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-warn-line", "--gw-bad-line"):
        assert token in src, f"校验徽标必须使用主题令牌 {token}"
    gate = src.split("function providerActionReady(p) {", 1)[1].split("function providerActionTip", 1)[0]
    assert "validationState(p)" in gate and "pending" in gate and "invalid" in gate


def test_admin_list_exposes_validation_fields():
    base = os.path.join(ROOT, "src/domains/mgmt")
    prov = open(os.path.join(base, "admin/sandbox_providers.py"), encoding="utf-8").read()
    assert "validation_status" in prov and "validation_error" in prov
    pre = open(os.path.join(base, "admin/executor_precheck.py"), encoding="utf-8").read()
    assert "EFFECTIVE_BLOCKED_PENDING_VALIDATION" in pre
    assert "EFFECTIVE_BLOCKED_INVALID_CREDENTIAL" in pre
    assert "REASON_CREDENTIAL_PENDING" in pre and "REASON_CREDENTIAL_INVALID" in pre



os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())


def _make_user():
    from src.domains.mgmt.auth import grape_account_db
    return grape_account_db.create_grape_account(
        f"dbxrei_{uuid.uuid4().hex[:8]}", email=None, password="pw")


@pytest.fixture()
def env_reissue(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    state = {"cids": [], "pids": [], "owners": []}

    def _insert(validation_status="invalid", scope="user", relay_key_id="auto",
                owner_name=""):
        owner = owner_name or f"dbxrei-owner-{uuid.uuid4().hex[:8]}"
        pid = f"rei-{uuid.uuid4().hex[:12]}"
        key_id = (f"rk-old-{uuid.uuid4().hex[:8]}" if relay_key_id == "auto"
                  else relay_key_id)
        now = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials "
                "(token_hash, name, cred_type, platform, status, scope, owner_name, "
                "credential_uid) VALUES (?,?,?,?,?,?,?,?)",
                (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:10]}",
                 "sandbox", "devbox", "active", scope, owner, str(uuid.uuid4())))
            cid = int(c.lastrowid)
            extra = {"relay_key_id": key_id,
                     "relay_key_name": f"grape-devbox-old-{key_id[-6:]}",
                     } if key_id else {}
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_config "
                "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
                "created_at, updated_at, updated_by, validation_status, validation_error, "
                "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, "rei-test", "devbox", "https://devbox.test", "enc:test",
                 json.dumps(extra), 1, 10, cid, str(uuid.uuid4()), "review", now, now,
                 "tester", validation_status, "", ""))
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_workers "
                "(provider_id, credential_id, role, created_by, created_at) "
                "VALUES (?,?,?,?,?)", (pid, cid, "primary", "tester", now))
            db.commit()
        state["pids"].append(pid)
        state["cids"].append(cid)
        state["owners"].append(owner)
        return pid, cid, owner

    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("AK", "SK"))
    try:
        yield _insert
    finally:
        owners = list(dict.fromkeys(state["owners"]))
        with db_lock:
            c = db.cursor()
            cids = {int(x) for x in state["cids"]}
            for owner in owners:
                c.execute("SELECT id FROM runtime_credentials WHERE owner_name=?",
                          (owner,))
                cids.update(int(r[0]) for r in (c.fetchall() or []))
            pids = {p for p in state["pids"] if p}
            for cid in cids:
                c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                          "WHERE runtime_credential_id=?", (cid,))
                pids.update(str(r[0]) for r in (c.fetchall() or []))
            for pid in pids:
                c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            for cid in cids:
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()
        try:
            from src.domains.mgmt.user import db as user_db
            for owner in owners:
                for scope in ("user", "global"):
                    user_db.set_meta_value(
                        f"devbox_reissue_state:{owner}:{scope}", "")
        except Exception:
            pass


def _resolve(dv, cid, user, scope="user"):
    return dv.resolve_devbox_credential_source(
        credential_id=int(cid), user=user, allow_exchange=True,
        exchange_spec={"scope": scope, "name": "", "max_sandboxes": 10})


def test_invalid_reissue_revokes_old_key_before_mint(env_reissue, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    owner = f"dbxrei-rev-{uuid.uuid4().hex[:8]}"
    rk_old = f"rk-old-{uuid.uuid4().hex[:8]}"
    pid, cid, owner = env_reissue(validation_status="invalid", relay_key_id=rk_old,
                          owner_name=owner)
    user = {"id": 1, "username": owner}
    order = []

    def _del(ak, sk, key_id):
        order.append(("revoke", key_id))
        return True

    def _mint(m, p, ak, sk, body=None):
        order.append(("mint", body))
        return {"api_key": "dbx-new", "id": "rk-new"}

    monkeypatch.setattr(dv, "_relay_delete_key", _del)
    monkeypatch.setattr(dv, "_relay_request", _mint)
    ref = _resolve(dv, cid, user)
    assert ref.source == dv.SOURCE_AK_SK_EXCHANGE
    assert ref.credential_id and int(ref.credential_id) != int(cid)
    assert [o[0] for o in order] == ["revoke", "mint"], "必须先回收旧 Key 再 mint"
    assert order[0][1] == rk_old
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
        assert int(c.fetchone()[0]) == 0
        c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config WHERE id=?",
                  (str(ref.provider_id),))
        row = c.fetchone()
    assert row and row[0] == "pending"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?",
                  (int(ref.credential_id),))
        for (npid,) in (c.fetchall() or []):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (npid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (npid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (npid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (int(ref.credential_id),))
        db.commit()


def test_revoke_failure_returns_409_without_mint(env_reissue, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    pid, cid, owner = env_reissue(validation_status="invalid")
    user = {"id": 1, "username": owner}
    minted = []
    monkeypatch.setattr(dv, "_relay_delete_key", lambda ak, sk, key_id: False)
    monkeypatch.setattr(dv, "_relay_request",
                        lambda *a, **k: minted.append(a) or {"api_key": "x", "id": "y"})
    with pytest.raises(HTTPException) as ei:
        _resolve(dv, cid, user)
    assert ei.value.status_code == 409
    assert ei.value.detail["reason"] == "reissue_requires_revoke"
    assert minted == [], "旧 Key 未回收成功前不得 mint"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        assert c.fetchone()[0] == "invalid"


def test_mint_failure_keeps_old_credential_invalid_and_audits(env_reissue, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    pid, cid, owner = env_reissue(validation_status="invalid")
    user = {"id": 1, "username": owner}
    monkeypatch.setattr(dv, "_relay_delete_key", lambda ak, sk, key_id: True)

    def _boom(*a, **k):
        raise HTTPException(status_code=502, detail={"code": 502, "message": "relay down"})

    monkeypatch.setattr(dv, "_relay_request", _boom)
    with pytest.raises(HTTPException) as ei:
        _resolve(dv, cid, user)
    assert ei.value.status_code == 502
    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status, validation_error "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        row = c.fetchone()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
        still_there = int(c.fetchone()[0])
        c.execute("SELECT COUNT(*) FROM audit_logs "
                  "WHERE event_type='devbox_credential_reissue_failed'")
        audited = int(c.fetchone()[0])
    assert still_there == 1, "mint 失败不得丢旧凭据"
    assert row[0] == "invalid" and row[1], "旧凭据必须显式置 invalid 并留原因"
    assert audited >= 1


def test_reissue_guard_blocks_concurrent_reissue(env_reissue):
    from src.domains.mgmt.routes import devbox as dv
    owner = f"dbxrei-conc-{uuid.uuid4().hex[:8]}"
    results = []

    def _worker():
        try:
            with dv._reissue_guard(owner, "user"):
                results.append("acquired")
        except HTTPException as e:
            results.append(e.detail.get("reason"))

    with dv._reissue_guard(owner, "user"):
        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=10)
    assert results == ["reissue_in_progress"]
    with pytest.raises(HTTPException) as ei:
        with dv._reissue_guard(owner, "user"):
            pass
    assert ei.value.detail["reason"] == "reissue_in_progress"


def test_reissue_hourly_cap_blocks(env_reissue):
    from src.domains.mgmt.routes import devbox as dv
    owner = f"dbxrei-cap-{uuid.uuid4().hex[:8]}"
    now = __import__("time").time()
    dv._write_reissue_state(owner, "user", {
        "in_progress": False, "started_at": 0, "last_completed_at": 0,
        "attempts": [now - 10, now - 20, now - 30]})
    try:
        with pytest.raises(HTTPException) as ei:
            with dv._reissue_guard(owner, "user"):
                pass
        assert ei.value.status_code == 409
        assert ei.value.detail["reason"] == "reissue_rate_limited"
    finally:
        dv._write_reissue_state(owner, "user", {})


def test_global_invalid_is_probed_not_reissued(env_reissue, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    pid, cid, _owner = env_reissue(validation_status="invalid", scope="global")
    user = {"id": 9, "username": "console-admin", "token_type": "admin"}
    monkeypatch.setattr(dv, "_ak_sk_or_empty",
                        lambda u: (_ for _ in ()).throw(AssertionError("global 不得读 AK/SK")))
    monkeypatch.setattr(dv, "_exchange_devbox_credential",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("global 不得换发")))
    out = dv._revalidate_provider(pid, cid, user)
    assert out["source"] == "existing_api_key"
    assert out["admin_action_required"] is True
    assert out["validation_status"] == "pending"


class _FakeCredStore:

    def __init__(self):
        self.names = {}

    def create(self, body, user):
        name = (body.name or "").strip()
        if name in self.names:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
        self.names[name] = True
        n = len(self.names)
        return {"id": n, "provider_id": f"p-{n}", "token": f"rta_{n}",
                "name": name, "scope": body.scope}


def _same_second_mint_names(monkeypatch, users, frozen="20261223010446"):
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt.routes import settings as st
    store = _FakeCredStore()
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    minted = []

    def _relay(method, path, ak, sk, body=None):
        minted.append(body["name"])
        return {"api_key": f"k-{len(minted)}", "id": f"rk-{len(minted)}"}

    monkeypatch.setattr(dv, "_relay_request", _relay)
    monkeypatch.setattr(st, "create_runtime_credential", store.create)
    monkeypatch.setattr(dv, "_queue_credential_validation",
                        lambda **kwargs: {"status": "pending",
                                          "job_id": "job-x", "queued": True})
    _real_strftime = time.strftime
    monkeypatch.setattr(
        dv.time, "strftime",
        lambda fmt, *a, **k: _real_strftime(fmt, *a, **k) if a else frozen)
    svc = dv.CredentialService()
    return [svc.mint(u, {"scope": "user", "name": ""},
                     ak="AK", sk="SK")["relay_key_name"] for u in users]


def test_same_second_reissues_get_distinct_key_names(monkeypatch):
    names = _same_second_mint_names(
        monkeypatch,
        [{"id": 1, "username": "dbxrei-alice"},
         {"id": 2, "username": "dbxrei-bob"}])
    assert len(names) == 2 and names[0] != names[1], names
    assert (names[0].rsplit("-", 1)[0] == names[1].rsplit("-", 1)[0]
            == "grape-devbox-20261223010446"), names


def test_key_name_format_has_no_username_and_hex_suffix(monkeypatch):
    names = _same_second_mint_names(
        monkeypatch, [{"id": 7, "username": "dbxrei-secret-name"}])
    name = names[0]
    assert re.fullmatch(r"grape-devbox-[0-9]{14}-[0-9a-f]{6}", name), name
    assert "secret-name" not in name and "dbxrei" not in name, name
    assert name.startswith("grape-devbox-20261223010446-"), name



os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())


def _make_user_hardening():
    from src.domains.mgmt.auth import grape_account_db
    return grape_account_db.create_grape_account(
        f"dbxp1_{uuid.uuid4().hex[:8]}", email=None, password="pw")


def _insert_provider(owner, validation_status="invalid", scope="user",
                     relay_key_id="rk-old", platform="devbox"):
    pid = f"p1-{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid) VALUES (?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:10]}",
             "sandbox", platform, "active", scope, owner, str(uuid.uuid4())))
        cid = int(c.lastrowid)
        extra = {"relay_key_id": relay_key_id,
                 "relay_key_name": "grape-devbox-old"} if relay_key_id else {}
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "p1-test", platform, "https://devbox.test", "enc:test-key",
             json.dumps(extra), 1, 10, cid, str(uuid.uuid4()), "review", now, now,
             "tester", validation_status, "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (pid, cid, "primary", "tester", now))
        db.commit()
    return pid, cid


def _delete_credential(cid: int) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=? AND runtime_credential_id>0", (cid,))
        for (pid,) in (c.fetchall() or []):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _cleanup_owner(owner: str) -> None:
    from src.domains.runtime.public import active_sandbox_credential_ids
    try:
        ids = [int(x) for x in (active_sandbox_credential_ids(owner, "devbox") or [])]
    except Exception:
        ids = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM runtime_credentials WHERE owner_name=? AND platform='devbox'",
                  (owner,))
        ids = list({*ids, *[int(r[0]) for r in (c.fetchall() or [])]})
        for cid in ids:
            c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                      "WHERE runtime_credential_id=?", (cid,))
            for (pid,) in (c.fetchall() or []):
                c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{owner}%",))
        db.commit()


@pytest.fixture()
def relay_env(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    monkeypatch.setattr(dv, "_get_ak_sk", lambda user: ("AKTEST", "SKTEST"))
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)
    yield monkeypatch


def _mint_recorder(dv, monkeypatch, delay=0.12):
    state = {"mints": [], "deletes": []}
    lock = threading.Lock()

    def _request(method, path, ak, sk, body=None):
        if method == "POST":
            with lock:
                n = len(state["mints"]) + 1
                state["mints"].append((path, body))
            time.sleep(delay)
            return {"api_key": f"dbx-key-{n}", "id": f"rk-{n}"}
        if method == "DELETE":
            with lock:
                state["deletes"].append(path)
            return {}

    monkeypatch.setattr(dv, "_relay_request", _request)
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: state["deletes"].append(key_id) or True)
    return state


def test_concurrent_first_create_mints_exactly_once(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user_hardening()
    owner = user["username"]
    state = _mint_recorder(dv, monkeypatch)
    results, errors = [], []

    def _worker():
        try:
            out = dv.create_devbox_credential(
                dv.DevBoxAutoCredBody(name="p1-conc"), user=user)
            results.append(out)
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    try:
        assert not errors, f"并发 create 不应失败: {errors}"
        assert len(state["mints"]) == 1, "并发首次签发必须只调用一次 relay mint"
        assert len(results) == 2
        assert sum(1 for r in results if r.get("reused")) == 1
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials "
                      "WHERE owner_name=? AND platform='devbox'", (owner,))
            n_cred = int(c.fetchone()[0])
            c.execute("SELECT p.id FROM runtime_credentials r "
                      "JOIN grape_t_sandbox_provider_config p "
                      "ON p.runtime_credential_id=r.id WHERE r.owner_name=?", (owner,))
            n_prov = len(c.fetchall() or [])
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs j "
                      "JOIN grape_t_sandbox_provider_config p ON p.id=j.provider_id "
                      "JOIN runtime_credentials r ON r.id=p.runtime_credential_id "
                      "WHERE r.owner_name=? AND j.job_type='validate_cred'", (owner,))
            n_jobs = int(c.fetchone()[0])
        assert n_cred == 1, "每用户只允许一枚自动换发凭据"
        assert n_prov == 1, "每凭据一个 Provider"
        assert n_jobs == 1, "pending 校验 job 只入队一条（去重）"
    finally:
        _cleanup_owner(owner)


def test_response_lost_retry_reuses_recent_mint(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user_hardening()
    owner = user["username"]
    state = _mint_recorder(dv, monkeypatch, delay=0.0)
    try:
        first = dv.create_devbox_credential(
            dv.DevBoxAutoCredBody(name="p1-retry"), user=user)
        second = dv.create_devbox_credential(
            dv.DevBoxAutoCredBody(name="p1-retry"), user=user)
        assert first.get("reused") is False and second.get("reused") is True
        assert len(state["mints"]) == 1, "重试不得再签发第二枚 Key"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials "
                      "WHERE owner_name=? AND platform='devbox'", (owner,))
            assert int(c.fetchone()[0]) == 1
    finally:
        _cleanup_owner(owner)


def test_delete_404_is_idempotent_success(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv

    def _raise_404(*a, **k):
        raise dv._RelayUpstreamError(502, {"code": 502, "message": "gone"},
                                     upstream_status=404)

    monkeypatch.setattr(dv, "_relay_request", _raise_404)
    assert dv._relay_delete_key("ak", "sk", "rk-gone") is True

    def _raise_500(*a, **k):
        raise dv._RelayUpstreamError(502, {"code": 502, "message": "down"},
                                     upstream_status=500)

    monkeypatch.setattr(dv, "_relay_request", _raise_500)
    assert dv._relay_delete_key("ak", "sk", "rk-bad") is False


def test_invalid_keeps_relay_key_archive(monkeypatch):
    from src.domains.mgmt import provider_validation as pv
    from src.domains.mgmt.routes import devbox
    owner = f"p1-keep-{uuid.uuid4().hex[:8]}"
    pid, cid = _insert_provider(owner, validation_status="pending")
    try:
        out = pv.apply_result(pid, ok=False, error="401 Unauthorized", source="worker")
        assert out["status"] == "invalid"
        assert out.get("relay_cleanup") is None
        assert out.get("relay_key_retained") is True
        with db_lock:
            c = db.cursor()
            c.execute("SELECT extra_config, validation_status "
                      "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            extra_raw, status = c.fetchone()
        assert status == "invalid"
        assert json.loads(extra_raw or "{}").get("relay_key_id") == "rk-old", \
            "invalid 默认不得永久删 Key 档案（否则重试无路可走）"
    finally:
        _delete_credential(cid)


def test_revoke_success_mint_failure_then_retry_succeeds(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user_hardening()
    owner = user["username"]
    pid, cid = _insert_provider(owner, validation_status="invalid")
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda o: (cid, "grape-devbox-old"))
    calls = {"mint": 0}
    deleted = []

    def _request(method, path, ak, sk, body=None):
        if method == "POST":
            calls["mint"] += 1
            if calls["mint"] == 1:
                raise HTTPException(status_code=502,
                                    detail={"code": 502, "message": "relay down"})
            return {"api_key": "dbx-key-new", "id": "rk-new"}
        return {}

    monkeypatch.setattr(dv, "_relay_request", _request)
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)
    try:
        with pytest.raises(HTTPException) as first:
            dv._revalidate_current_user(user)
        assert first.value.status_code == 502
        with db_lock:
            c = db.cursor()
            c.execute("SELECT extra_config, validation_status, validation_error "
                      "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            extra_raw, status, verr = c.fetchone()
        extra = json.loads(extra_raw or "{}")
        assert deleted == ["rk-old"], "旧 Key 只删一次"
        assert not (extra.get("relay_key_id") or ""), "删除成功必须立刻清 relay_key_id"
        assert extra.get("relay_key_reclaimed_at"), "必须留回收戳作为幂等判据"
        assert status == "invalid" and verr, "mint 失败保留旧凭据 invalid + 真因"

        second = dv._revalidate_current_user(user)
        assert second["reissued"] is True
        assert second["validation_status"] == "pending"
        assert deleted == ["rk-old"], "已删的 Key 不得再删第二次"
        assert calls["mint"] == 2
        with db_lock:
            c = db.cursor()
            c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (str(second["provider_id"]),))
            assert c.fetchone()[0] == "pending"
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert int(c.fetchone()[0]) == 0, "换发成功后旧 Provider 台账被清理"
    finally:
        _cleanup_owner(owner)


def test_reissue_guard_failure_does_not_start_cooldown():
    from src.domains.mgmt.routes import devbox as dv
    owner = f"p1-guard-{uuid.uuid4().hex[:8]}"
    try:
        with pytest.raises(RuntimeError):
            with dv._reissue_guard(owner, "user") as g:
                g.ok = False
                raise RuntimeError("mint boom")
        with dv._reissue_guard(owner, "user"):
            pass
        with pytest.raises(HTTPException) as ei:
            with dv._reissue_guard(owner, "user"):
                pass
        assert ei.value.detail["reason"] == "reissue_in_progress"
    finally:
        dv._write_reissue_state(owner, "user", {})


def _claim_hardening(pid, cid, capabilities, worker_version="pkg-1"):
    from src.domains.mgmt.public import claim_sandbox_probe_job
    return claim_sandbox_probe_job(
        [pid], worker_name="w-p1", worker_version=worker_version,
        credential_id=cid, capabilities=capabilities, limit=1)


def test_new_create_without_worker_blocks_business_job(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    user = _make_user_hardening()
    owner = user["username"]
    _mint_recorder(dv, monkeypatch, delay=0.0)
    out = dv.create_devbox_credential(dv.DevBoxAutoCredBody(name="p1-gate"), user=user)
    cid, pid = int(out["id"]), str(out["provider_id"])
    try:
        assert out["validation_status"] == "pending"
        assert out["validation_job_id"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT validation_status, enabled FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (pid,))
            status, enabled = c.fetchone()
        assert status == "pending" and int(enabled) == 1

        scan_jid = enqueue_sandbox_worker_job(pid, "scan", created_by="tester",
                                              payload={"provider_id": pid})
        jobs = _claim_hardening(pid, cid, {"job_types": ["scan", "validate_cred"]})
        assert [j["job_type"] for j in jobs] == ["validate_cred"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (scan_jid,))
            assert c.fetchone()[0] == "queued", "pending Provider 的业务 job 必须保持排队"
    finally:
        _cleanup_owner(owner)


def test_legacy_devbox_blank_is_not_valid_but_cube_stays_usable():
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    owner = f"p1-gate-{uuid.uuid4().hex[:8]}"
    dbx_pid, dbx_cid = _insert_provider(owner, validation_status="", relay_key_id="",
                                        platform="devbox")
    cube_pid, cube_cid = _insert_provider(owner, validation_status="", relay_key_id="",
                                          platform="cube")
    try:
        dbx_job = enqueue_sandbox_worker_job(dbx_pid, "scan", created_by="tester")
        cube_job = enqueue_sandbox_worker_job(cube_pid, "scan", created_by="tester")
        assert _claim_hardening(dbx_pid, dbx_cid, {"job_types": ["scan"]}) == []
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (dbx_job,))
            assert c.fetchone()[0] == "queued"
        jobs = _claim_hardening(cube_pid, cube_cid, {"job_types": ["scan"]})
        assert [j["job_id"] for j in jobs] == [cube_job]
    finally:
        _delete_credential(dbx_cid)
        _delete_credential(cube_cid)


def test_legacy_devbox_blank_claim_self_heals():
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    owner = f"p1-heal-{uuid.uuid4().hex[:8]}"
    pid, cid = _insert_provider(owner, validation_status="", relay_key_id="",
                                platform="devbox")
    try:
        enqueue_sandbox_worker_job(pid, "scan", created_by="tester")
        assert _claim_hardening(pid, cid, {"job_types": ["scan"]}) == []
        with db_lock:
            c = db.cursor()
            c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (pid,))
            assert c.fetchone()[0] == "pending", "legacy '' 必须在 claim 入口自愈为 pending"
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND job_type='validate_cred'", (pid,))
            assert int(c.fetchone()[0]) == 1, "必须补种一条 validate_cred job"
        jobs = _claim_hardening(pid, cid, {"job_types": ["validate_cred"]})
        assert [j["job_type"] for j in jobs] == ["validate_cred"]
    finally:
        _delete_credential(cid)


def test_attach_existing_pending_key_resets_pending_and_enqueues(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user_hardening()
    owner = user["username"]
    pid, cid = _insert_provider(owner, validation_status="pending")
    state = _mint_recorder(dv, monkeypatch, delay=0.0)
    try:
        out = dv.create_devbox_credential(dv.DevBoxAutoCredBody(name="p1-attach"),
                                          user=user)
        assert out["reused"] is True and state["mints"] == []
        assert out["validation_status"] == "pending" and out["validation_job_id"]
        assert int(out["id"]) == cid and out["provider_id"] == pid
    finally:
        _delete_credential(cid)


def test_attach_invalid_rotates_and_retires_old_provider(relay_env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user_hardening()
    owner = user["username"]
    pid, cid = _insert_provider(owner, validation_status="invalid")
    state = _mint_recorder(dv, monkeypatch, delay=0.0)
    try:
        out = dv.create_devbox_credential(dv.DevBoxAutoCredBody(name="p1-attach-inv"),
                                          user=user)
        assert out.get("reused") is False
        assert out["validation_status"] == "pending"
        assert len(state["mints"]) == 1 and state["deletes"] == ["rk-old"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert int(c.fetchone()[0]) == 0, "旧 Provider 必须被替换清理"
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
            assert int(c.fetchone()[0]) == 0
            c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (str(out["provider_id"]),))
            assert c.fetchone()[0] == "pending", "新 key 在 Worker 校验前不得 valid"
    finally:
        _cleanup_owner(owner)


def _missing(reason, scope):
    from src.domains.mgmt import credential_source as cs
    from src.domains.mgmt.routes import devbox as dv
    ref = cs.CredentialRef(source=cs.SOURCE_MISSING, reason=reason, scope=scope)
    return dv._missing_payload(ref)


def test_personal_missing_copy_points_to_regenerate_not_api_key_setup():
    from src.domains.mgmt.routes import devbox as dv
    for scope in ("personal", "repo", ""):
        for reason in (dv.REASON_API_KEY_MISSING, dv.REASON_CREDENTIAL_MISSING):
            status, body = _missing(reason, scope)
            msg = body["message"]
            assert status == 409
            assert "重新生成" in msg
            assert "General Settings" not in msg, msg
            assert "配置 API Key" not in msg and "配置 API key" not in msg, msg


def test_aksk_and_relay_copy_point_to_right_owner():
    from src.domains.mgmt.routes import devbox as dv
    status, body = _missing(dv.REASON_AKSK_MISSING, "personal")
    assert status == 400 and "General Settings" in body["message"]
    assert "API key" not in body["message"]
    status, body = _missing(dv.REASON_RELAY_UNAVAILABLE, "personal")
    assert status == 404 and "管理员" in body["message"]


def test_global_missing_copy_points_to_admin_provider_rebind():
    from src.domains.mgmt.routes import devbox as dv
    for reason in (dv.REASON_API_KEY_MISSING, dv.REASON_CREDENTIAL_MISSING):
        status, body = _missing(reason, "global")
        msg = body["message"]
        assert status == 409
        assert "管理员" in msg and "Provider" in msg
        assert "General Settings" not in msg



os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())


def test_cleanup_handler_is_registered_per_platform():
    calls = []

    def _handler(credential_id, *, reclaim):
        calls.append((credential_id, reclaim))
        return {"status": "ok"}

    pv.register_cleanup_handler("plat-a", _handler)
    try:
        assert pv.cleanup_handler("plat-a") is _handler
        assert pv.cleanup_handler("plat-unknown") is None
        assert pv._run_cleanup("plat-a", 7, reclaim=True) == {"status": "ok"}
        assert pv._run_cleanup("plat-unknown", 7, reclaim=True) is None
        assert calls == [(7, True)]
    finally:
        pv.register_cleanup_handler("plat-a", None)
    assert pv.cleanup_handler("plat-a") is None


def test_cleanup_handler_repeat_registration_last_wins():
    pv.register_cleanup_handler("plat-b", lambda cid, *, reclaim: {"n": 1})
    try:
        pv.register_cleanup_handler("plat-b", lambda cid, *, reclaim: {"n": 2})
        assert pv._run_cleanup("plat-b", 1, reclaim=False) == {"n": 2}
    finally:
        pv.register_cleanup_handler("plat-b", None)


def _resolver(providers=None, creds=None, cands=None, prov_for_cred=None):
    return cs.CredentialSourceResolver(
        provider_reader=dict(providers or {}).get,
        credential_reader=dict(creds or {}).get,
        candidates_reader=lambda owner, platform, repo_key="": list(cands or []),
        provider_for_credential_reader=dict(prov_for_cred or {}).get,
    )


def test_resolver_composes_strategies_in_order():
    resolver = _resolver()
    assert [s.name for s in resolver.strategies] == [
        "existing_key", "exchange", "missing"]


def test_existing_key_strategy_wins_without_exchange():
    calls = []
    resolver = _resolver(
        creds={12: {"scope": "user"}}, cands=[(12, "user")],
        prov_for_cred={12: {"provider_id": "p12", "api_key_present": True}})
    ref = resolver.resolve(
        user={"username": "u"}, platform="sandbox", allow_exchange=True,
        exchange_fn=lambda **kw: calls.append(kw) or cs.CredentialRef())
    assert ref.source == cs.SOURCE_EXISTING_KEY
    assert ref.credential_id == 12 and ref.provider_id == "p12"
    assert calls == []


def test_credential_service_reuses_recent_mint_without_second_mint(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv

    minted = []
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("AK", "SK"))
    monkeypatch.setattr(dv, "_mint_guard", lambda owner: nullcontext())
    monkeypatch.setattr(dv, "_recent_auto_credential",
                        lambda owner: (4242, "grape-devbox-1"))
    monkeypatch.setattr(dv, "_provider_row_for_credential",
                        lambda cid: ("p-4242", {"validation_status": "pending"}))
    monkeypatch.setattr(dv, "_exchange_devbox_credential",
                        lambda *a, **k: minted.append(k) or {})

    ref = cs.CredentialRef(source=cs.SOURCE_MISSING, scope="user")
    out = dv._credential_service.exchange(
        {"id": 1, "username": "u"}, {"scope": "user", "name": "n"}, ref)
    assert out.source == cs.SOURCE_EXISTING_KEY
    assert out.credential_id == 4242 and out.provider_id == "p-4242"
    assert minted == [], "锁内复核命中最近 mint 时必须复用，不得第二次签发"


def test_quota_guard_blocks_valid_existing_credential(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv

    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: True)
    monkeypatch.setattr(dv, "_existing_auto_credential_info",
                        lambda owner: (7, "grape-devbox-old"))
    monkeypatch.setattr(dv, "_validation_status_for_credential",
                        lambda cid: "valid")
    with pytest.raises(Exception) as ei:
        dv._quota_guard.ensure_create_allowed("u")
    assert getattr(ei.value, "status_code", None) == 409
    assert ei.value.detail["reason"] == "already_valid"
