"""[devbox pull-worker machine pool 2026-12] install-pool functional tests.

Real SQLite (conftest init_database creates grape_t_install_hosts /
grape_t_install_records via _NEW_TABLES + migration 202612040001); route-level
TestClient on a local FastAPI app mounting install.router with require_admin
overridden. Covers:
  - host CRUD + bootstrap command minting a machine-level rta_ (cred_type='pull')
  - pending claim atomicity (two claims -> exactly one wins)
  - capacity full -> deterministic error message
  - failed install keeps the user credential + releases the reserved slot
  - report writeback (succeeded / failed) on record + host
  - devbox 4th-card trigger queues a record when a healthy host exists
"""
import time
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# token_cipher uses kernel.crypto; tests use a fixed synthetic key (32 bytes,
# not a real secret), same shape as tests/mgmt/test_issue_4481_beta_apply_email.py
import base64 as _b64
import os as _os
_os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                       _b64.urlsafe_b64encode(bytes(range(32))).decode())

_MOCK_ADMIN = {"id": 1, "username": "pool-admin", "token_type": "admin"}


def _app() -> FastAPI:
    from src.domains.mgmt.routes import install
    from src.api.deps import require_admin
    app = FastAPI()
    app.include_router(install.router)
    app.dependency_overrides[require_admin] = lambda: _MOCK_ADMIN
    return app


@pytest.fixture()
def client():
    with TestClient(_app()) as c:
        yield c
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM grape_t_install_records")
        c2.execute("DELETE FROM grape_t_install_hosts WHERE credential_id > 0")
        db.commit()


def _cleanup_tables():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_install_records")
        c.execute("DELETE FROM grape_t_install_hosts")
        db.commit()


def _insert_host(name: str, cred_id: int, max_instances: int = 10,
                 current: int = 0, fresh: bool = True, enabled: int = 1) -> int:
    """2026-12-05 ruling 18: hosts carry no live state; freshness is simulated on
    the machine credential's runtime_credentials.last_seen_at (heartbeat chain)."""
    _set_cred_seen(cred_id, fresh=fresh)
    from src.kernel.session_manager import db, db_lock
    from src.kernel.id_gen import uuid7_str as _u7
    hid = _u7()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_install_hosts "
                  "(id, name, credential_id, max_instances, enabled, current_instances) "
                  "VALUES (?,?,?,?,?,?)",
                  (hid, name, cred_id, max_instances, enabled, current))
        db.commit()
        return hid


def _set_cred_seen(cred_id: int, fresh: bool = True):
    """Simulate the heartbeat chain on a credential row (last_seen_at column)."""
    from src.kernel.session_manager import db, db_lock
    seen = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()) if fresh else "2020-01-01 00:00:00"
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET last_seen_at=? WHERE id=?", (seen, cred_id))
        db.commit()


def _insert_user_credential(token: str, name: str, cred_type: str = "worker") -> int:
    import hashlib
    from src.domains.runtime import public as rt_pub
    from src.kernel.sandbox_uid import new_provider_uid
    res = rt_pub.insert_runtime_credential(
        hashlib.sha256(token.encode()).hexdigest(), name, "global", "",
        "pool-user", "", "", cred_type=cred_type, platform="",
        credential_uid=new_provider_uid())
    assert res.get("action") == "inserted"
    return res["id"]


def _insert_record(host_id: int, owner: str, user_cred_id: int, token: str) -> int:
    from src.kernel.session_manager import db, db_lock
    from src.kernel.crypto import encrypt
    with db_lock:
        c = db.cursor()
        from src.kernel.id_gen import uuid7_str as _u7
        rid = _u7()
        c.execute("INSERT INTO grape_t_install_records "
                  "(id, owner_name, host_id, credential_id, token_cipher, status) VALUES (?,?,?,?,?,'pending')",
                  (rid, owner, host_id, user_cred_id, encrypt(token)))
        db.commit()
        return rid


def _host_row(hid: str) -> tuple:
    from src.domains.mgmt.routes import install as _ir
    return _ir._host_row(hid)


def _record_row(rid: int):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, failure_reason, log_excerpt, finished_at "
                  "FROM grape_t_install_records WHERE id=?", (rid,))
        return c.fetchone()


class TestInstallHostCrud:

    def test_create_mints_pull_credential_and_bootstrap_command(self, client, monkeypatch):
        """POST creates host + machine-level rta_ with cred_type='pull'."""
        # 本用例断言 bootstrap_command 里的控制器基址，必须自带确定主基址：
        # 真实部署从 configs/server-config.json 读 server_base_url（gitignored），
        # 洁净 CI 环境无该文件时会退化到空串（e2e 实测同样如此）。这里显式注入。
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        r = client.post("/api/admin/install-hosts", json={"name": "pool-host-1", "max_instances": 5})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["name"] == "pool-host-1"
        assert d["token"].startswith("rta_")
        assert "/api/runtime/install-pull" in d["bootstrap_command"]
        assert "--server" in d["bootstrap_command"]
        # machine credential really is cred_type=pull + active
        # (response is uid-first: DB-internal ids never leave the API, so map
        # uid -> id via the id/uid pair query before asserting cred_type)
        from src.domains.runtime import public as rt_pub
        assert d["credential_uid"]
        pairs = rt_pub.read_all_any("runtime_credential_id_uid_pairs") or []
        uid2id = {row[1]: int(row[0]) for row in pairs}
        ctype = rt_pub.read_one_any("runtime_credential_type_by_id", (uid2id[d["credential_uid"]],))
        assert (ctype[0] or "").lower() == "pull"

    def test_create_rejects_bad_capacity(self, client):
        r = client.post("/api/admin/install-hosts", json={"max_instances": 0})
        assert r.status_code == 400

    def test_create_without_external_base_returns_400(self, client, monkeypatch):
        """Issue #6667：未配置对外基址 → 明确 400，不再返回空 bootstrap 命令。"""
        from src.domains.mgmt.routes import install as _ir
        from src.domains.mgmt.user import db as user_db
        _cleanup_tables()
        monkeypatch.setattr(_ir, "_server_config", lambda: {})
        monkeypatch.setattr(user_db, "get_server_base_url",
                            lambda: "http://localhost:3000")
        r = client.post("/api/admin/install-hosts", json={"name": "no-base-host"})
        assert r.status_code == 400, r.text
        assert "base URL" in r.json()["detail"]["message"]
        # 铸凭据前拒绝：不留孤儿 host / 凭据
        from src.domains.runtime import public as rt_pub
        assert rt_pub.read_one_any("credential_id_by_name", ("no-base-host",)) is None

    def test_create_rolls_back_minted_credential_when_uid_lookup_fails(self, client, monkeypatch):
        """REQ-D01/D08: 铸凭据后 uid 反查失败 → 已铸凭据必须被吊销（半注册态不留孤儿）。"""
        from src.domains.runtime import public as rt_pub
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        monkeypatch.setattr(rt_pub, "credential_id_by_uid_any", lambda uid: None)
        r = client.post("/api/admin/install-hosts", json={"name": "rollback-host-1"})
        assert r.status_code == 500, r.text
        assert rt_pub.read_one_any("credential_id_by_name", ("rollback-host-1",)) is None, (
            "uid 反查失败后已铸机器凭据仍在（孤儿凭据，注册回滚缺失）")

    def test_create_rolls_back_minted_credential_when_host_insert_fails(self, client, monkeypatch):
        """REQ-D01/D08: host 行插入失败（主键冲突）→ 凭据吊销 + 不残留 host 行。"""
        from src.domains.runtime import public as rt_pub
        import src.kernel.id_gen as id_gen
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        hid = _insert_host("existing-host", 0)
        before = len(rt_pub.read_all_any("runtime_credential_id_uid_pairs") or [])
        monkeypatch.setattr(id_gen, "uuid7_str", lambda: hid)
        # 插入冲突的原异常向上抛（500 由上层异常处理器给客户端），回滚在本路由内完成
        with pytest.raises(Exception):
            client.post("/api/admin/install-hosts", json={"name": "rollback-host-2"})
        assert rt_pub.read_one_any("credential_id_by_name", ("rollback-host-2",)) is None, (
            "host 行插入失败后已铸机器凭据仍在（孤儿凭据，注册回滚缺失）")
        assert len(rt_pub.read_all_any("runtime_credential_id_uid_pairs") or []) == before

    def test_list_update_delete(self, client, monkeypatch):
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        r = client.post("/api/admin/install-hosts", json={"name": "crud-host"})
        hid = r.json()["id"]
        lst = client.get("/api/admin/install-hosts").json()["hosts"]
        assert any(h["id"] == hid for h in lst)
        upd = client.put(f"/api/admin/install-hosts/{hid}", json={"max_instances": 3, "enabled": 0})
        assert upd.status_code == 200
        assert _host_row(hid)[3] == 3 and _host_row(hid)[5] == 0
        # max below current is rejected
        _set_current(hid, 2)
        r2 = client.put(f"/api/admin/install-hosts/{hid}", json={"max_instances": 1})
        assert r2.status_code == 409
        dele = client.delete(f"/api/admin/install-hosts/{hid}")
        assert dele.status_code == 200
        assert dele.json()["credential_revoked"] is True
        assert _host_row(hid) is None
        # revocation chain: credential row deleted -> auth 401
        token = r.json()["token"]
        r3 = client.get("/api/install/pending", headers={"Authorization": f"Bearer {token}"})
        assert r3.status_code == 401

    def test_update_host_writes_audit_log(self, client, monkeypatch):
        """C3（QA 2026-12-08 Critical）：容量/启停改动必须留痕操作者与旧→新值。"""
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        r = client.post("/api/admin/install-hosts", json={"name": "audit-host"})
        hid = r.json()["id"]
        calls = []

        class _Rec:
            def info(self, msg, *a, **k):
                calls.append(msg)

            def warning(self, msg, *a, **k):
                calls.append(msg)

            def error(self, msg, *a, **k):
                calls.append(msg)

        from src.domains.mgmt.routes import install as _install
        monkeypatch.setattr(_install, "log", _Rec())
        upd = client.put(f"/api/admin/install-hosts/{hid}",
                         json={"max_instances": 4, "enabled": 0})
        assert upd.status_code == 200, upd.text
        hit = [m for m in calls if "host updated" in m]
        assert hit, calls
        msg = hit[0]
        assert hid in msg and _MOCK_ADMIN["username"] in msg
        assert "max_instances 1->4" in msg and "enabled 1->0" in msg
        # C3 (r14): the append-only auth_audit chain must carry the update too
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT event_type, detail FROM audit_logs "
                      "WHERE event_type='install_host_updated' ORDER BY id DESC LIMIT 1")
            row = c.fetchone()
        assert row, "install_host_updated audit row missing"
        detail = json.loads(row[1]) if isinstance(row[1], str) else (row[1] or {})
        assert detail.get("hid") == hid
        assert "max_instances 1->4" in detail.get("changes", "")


def _set_current(hid: int, val: int):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_install_hosts SET current_instances=? WHERE id=?", (val, hid))
        db.commit()


class TestPendingClaim:

    def test_two_claims_exactly_one_wins(self, client):
        """Two sequential pulls of the same pending record: first gets the task,
        second is idle (guarded UPDATE makes the claim atomic)."""
        _cleanup_tables()
        machine_tok = "rta_machine_claim_1"
        cred = _insert_user_credential(machine_tok, "machine-claim-1", cred_type="pull")
        hid = _insert_host("claim-host", cred, max_instances=5)
        user_tok = "rta_user_claim_1"
        ucred = _insert_user_credential(user_tok, "user-claim-1")
        rid = _insert_record(hid, "claimer", ucred, user_tok)
        headers = {"Authorization": f"Bearer {machine_tok}"}
        r1 = client.get("/api/install/pending", headers=headers)
        assert r1.status_code == 200, r1.text
        task = r1.json()["task"]
        assert task and task["record_id"] == rid
        assert task["token"] == user_tok
        assert task["root"] is True
        r2 = client.get("/api/install/pending", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["task"] is None
        assert _record_row(rid)[0] == "dispatched"

    def test_pending_is_pure_claim_no_host_write(self, client):
        """Ruling 6/18 (2026-12-05): pending is PURE claim -- no heartbeat /
        resource semantics here (heartbeat chain is the only live-state writer;
        install_hosts has no last_seen_at/cpus columns at all)."""
        _cleanup_tables()
        machine_tok = "rta_machine_hb"
        cred = _insert_user_credential(machine_tok, "machine-hb", cred_type="pull")
        hid = _insert_host("hb-host", cred)
        before = _host_row(hid)
        r = client.get("/api/install/pending?cpus=8&mem_total_mb=16384",
                       headers={"Authorization": f"Bearer {machine_tok}"})
        assert r.status_code == 200, r.text
        assert r.json()["task"] is None
        assert _host_row(hid) == before  # zero host-table writes on idle poll

    def test_rejected_report_warn_dedupes_by_value(self, client, monkeypatch):
        """Issue #6667 验收 4：claim 每 30s 一轮，同一被拒自报值只 warn 一次，
        取值变化再 warn（定位够用、不刷屏）。"""
        from src.domains.mgmt.routes import install as _ir
        monkeypatch.setattr(_ir, "_server_config", lambda: {
            "server_base_url": "https://grape.example.com",
        })
        _cleanup_tables()
        machine_tok = "rta_machine_reject_1"
        cred = _insert_user_credential(machine_tok, "machine-reject-1", cred_type="pull")
        hid = _insert_host("reject-host", cred)
        monkeypatch.setattr(_ir, "_LAST_REJECT_WARN", {})
        monkeypatch.setattr(_ir, "_LAST_DECISION", ())
        warns = []

        class _Rec:
            def warning(self, msg, *a, **k):
                warns.append(msg)

            def info(self, msg, *a, **k):
                pass

            def error(self, msg, *a, **k):
                pass

        monkeypatch.setattr(_ir, "log", _Rec())
        headers = {"Authorization": f"Bearer {machine_tok}"}

        def _poll(server_url):
            r = client.get("/api/install/pending", headers=headers,
                           params={"server_url": server_url})
            assert r.status_code == 200, r.text

        _poll("http://evil1.example.com:8080")
        _poll("http://evil1.example.com:8080")
        assert len(warns) == 1, warns
        assert "outside the allowlist" in warns[0] and "evil1.example.com" in warns[0]
        _poll("http://evil2.example.com:8080")
        assert len(warns) == 2, warns
        assert "evil2.example.com" in warns[1]
        # 去噪状态按 host 键控；落回白名单内自报清掉条目（值合法时不再残留）
        _poll("https://grape.example.com")
        assert _ir._LAST_REJECT_WARN == {}

    def test_host_cred_alive_accepts_iso_tz_timestamp(self, client):
        """e2e 2026-12-05 (MySQL backend): last_seen_at comes back tz-aware ISO
        ('2026-12-05T04:11:52.341926+00:00'); the alive check must parse it,
        not fail-closed (which made the whole pool permanently unavailable)."""
        _cleanup_tables()
        from src.domains.mgmt.routes import install as _ir
        host = _ir._host_row  # row: (id,name,cred_id,max,platform,enabled,current,last_install,last_error)
        ok = _ir._parse_db_ts("2026-12-05T04:11:52.341926+00:00")
        assert ok is not None
        # tz-aware UTC epoch is exact (no tz-stripping skew): a timestamp
        # exactly 61s ago in UTC must read 61s ago, not shifted by local tz
        import time as _t
        import datetime as _dt
        past_utc = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=61))
        assert abs((_t.time() - 61) - _ir._parse_db_ts(past_utc.isoformat())) < 2
        # naive form is interpreted as server-local (the sqlite write shape)
        naive_now = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime())
        assert abs(_t.time() - _ir._parse_db_ts(naive_now)) < 3600
        # plain sqlite form still parses
        assert _ir._parse_db_ts("2026-12-05 04:11:52") is not None
        # garbage -> None (fail-closed / aged-out at callers)
        assert _ir._parse_db_ts("not-a-ts") is None
        assert _ir._parse_db_ts("") is None

    def test_undecryptable_token_marks_failed_500(self, client):
        """P2 (spec 12-3): token decrypt failure never delivers an empty token:
        record -> failed, slot released, this claim answers 500."""
        _cleanup_tables()
        machine_tok = "rta_machine_dec"
        mcred = _insert_user_credential(machine_tok, "machine-dec", cred_type="pull")
        hid = _insert_host("dec-host", mcred, max_instances=2)
        user_tok = "rta_user_dec"
        ucred = _insert_user_credential(user_tok, "user-dec")
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            from src.kernel.id_gen import uuid7_str as _u7
            rid = _u7()
            c.execute("INSERT INTO grape_t_install_records "
                      "(id, owner_name, host_id, credential_id, token_cipher, status) "
                      "VALUES (?,?,?,?,?,'pending')",
                      (rid, "dec-user", hid, ucred, "not-a-cipher"))
            db.commit()
        _set_current(hid, 1)
        r = client.get("/api/install/pending", headers={
            "Authorization": f"Bearer {machine_tok}"})
        assert r.status_code == 500, r.text
        rec = _record_row(rid)
        assert rec[0] == "failed" and "decrypt" in rec[2]
        assert _host_row(hid)[6] == 0  # slot released

    def test_reclaim_dispatched_never_reported(self, client):
        """P0 (spec 12-1): dispatched past the install timeout + margin with no
        report -> aborted + slot released (pull crash / stuck subprocess)."""
        _cleanup_tables()
        machine_tok = "rta_machine_r0"
        mcred = _insert_user_credential(machine_tok, "machine-r0", cred_type="pull")
        hid = _insert_host("r0-host", mcred, max_instances=2)
        user_tok = "rta_user_r0"
        ucred = _insert_user_credential(user_tok, "user-r0")
        rid = _insert_record(hid, "r0-user", ucred, user_tok)
        headers = {"Authorization": f"Bearer {machine_tok}"}
        task = client.get("/api/install/pending", headers=headers).json()["task"]
        assert task and task["record_id"] == rid
        assert _host_row(hid)[6] == 0  # queue-time reservation was 0 here
        # age the dispatched_at past the reclaim window
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_install_records SET dispatched_at=? WHERE id=?",
                      ("2020-01-01 00:00:00", rid))
            db.commit()
        _set_current(hid, 1)  # simulate the still-held slot
        r = client.get("/api/install/pending", headers=headers)
        assert r.status_code == 200
        rec = _record_row(rid)
        assert rec[0] == "aborted" and "reclaimed" in rec[2]
        assert _host_row(hid)[6] == 0  # slot released by the sweep

    def test_reclaim_pending_on_dead_host(self, client):
        """P0: pending marooned on a dead host (credential stale) -> aborted
        + slot released; a live host's record is claimed normally by the poll."""
        _cleanup_tables()
        dead_tok = "rta_machine_dead"
        dead_cred = _insert_user_credential(dead_tok, "machine-dead", cred_type="pull")
        live_tok = "rta_machine_r1"
        live_cred = _insert_user_credential(live_tok, "machine-r1", cred_type="pull")
        dead_host = _insert_host("dead-host", dead_cred)
        live_host = _insert_host("live-host", live_cred)
        user_tok = "rta_user_r1"
        ucred = _insert_user_credential(user_tok, "user-r1")
        rid_dead = _insert_record(dead_host, "r1-dead", ucred, user_tok)
        rid_live = _insert_record(live_host, "r1-live", ucred, user_tok)
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_install_records SET created_at=? WHERE id=?",
                      ("2020-01-01 00:00:00", rid_dead))
            db.commit()
        _set_current(dead_host, 1)
        _set_cred_seen(dead_cred, fresh=False)  # dead host credential gone stale
        r = client.get("/api/install/pending", headers={
            "Authorization": f"Bearer {live_tok}"})
        assert r.status_code == 200
        assert _record_row(rid_dead)[0] == "aborted"
        assert _host_row(dead_host)[6] == 0  # dead slot released by the sweep
        # live host: same poll claims its record normally (not reclaimed)
        assert _record_row(rid_live)[0] == "dispatched"

    def test_non_pull_credential_rejected(self, client):
        _cleanup_tables()
        user_tok = "rta_user_notpull"
        _insert_user_credential(user_tok, "not-a-pull-cred")
        r = client.get("/api/install/pending", headers={"Authorization": f"Bearer {user_tok}"})
        assert r.status_code == 401

    def test_wrong_token_rejected(self, client):
        r = client.get("/api/install/pending", headers={"Authorization": "Bearer rta_nope"})
        assert r.status_code == 401


class TestCapacityAndQueue:

    def test_capacity_full_deterministic_error(self):
        """All hosts full -> the spec's deterministic message, no 'retry later'."""
        _cleanup_tables()
        from src.domains.mgmt.routes import install as _ir
        from fastapi import HTTPException
        cred = _insert_user_credential("rta_cap_host", "cap-host")
        _insert_host("full-host", cred, max_instances=1, current=1)
        with pytest.raises(HTTPException) as ei:
            _ir._pick_install_host()
        assert ei.value.status_code == 409
        assert "已满" in str(ei.value.detail)

    def test_queue_reserves_and_failure_releases(self, client):
        """Queue reserves the slot atomically; failed install releases it AND
        keeps the user credential active (spec section 9)."""
        _cleanup_tables()
        machine_tok = "rta_machine_q"
        mcred = _insert_user_credential(machine_tok, "machine-q", cred_type="pull")
        _insert_host("q-host", mcred, max_instances=2, current=0)
        from src.domains.mgmt.routes import install as _ir
        user_tok = "rta_user_q"
        ucred = _insert_user_credential(user_tok, "user-q")
        queued = _ir._queue_install_record("queue-user", ucred, user_tok)
        assert queued["record_id"]
        hid = queued["host_id"]
        assert _host_row(hid)[6] == 1
        # pull claims + reports failure
        r = client.get("/api/install/pending", headers={"Authorization": f"Bearer {machine_tok}"})
        rid = r.json()["task"]["record_id"]
        rep = client.post("/api/install/report", json={
            "record_id": rid, "status": "failed", "exit_code": 1,
            "log_lines": ["line1", "line2"], "failure_reason": "install script exit code 1"},
            headers={"Authorization": f"Bearer {machine_tok}"})
        assert rep.status_code == 200
        rec = _record_row(rid)
        assert rec[0] == "failed" and rec[1] == 1
        assert "exit code 1" in rec[2] and "line2" in rec[3]
        assert _host_row(hid)[6] == 0  # slot released
        # credential KEPT: still active + resolvable by token hash
        import hashlib
        from src.domains.runtime import public as rt_pub
        row = rt_pub.read_one_any("runtime_credential_scope_by_token",
                                  (hashlib.sha256(user_tok.encode()).hexdigest(),))
        assert row is not None

    def test_duplicate_terminal_report_does_not_rededuct_slot(self, client):
        """Idempotency gate: a replayed terminal report must not release a
        second capacity slot. A second queued record keeps one slot occupied,
        so the replay would take current_instances to 0 without the gate."""
        _cleanup_tables()
        machine_tok = "rta_machine_dup"
        mcred = _insert_user_credential(machine_tok, "machine-dup", cred_type="pull")
        hid = _insert_host("dup-host", mcred, max_instances=2, current=0)
        from src.domains.mgmt.routes import install as _ir
        user_tok = "rta_user_dup"
        ucred = _insert_user_credential(user_tok, "user-dup")
        queued = _ir._queue_install_record("dup-user", ucred, user_tok)
        assert queued["record_id"]
        _ir._queue_install_record("dup-user-2", ucred, user_tok)
        assert _host_row(hid)[6] == 2
        headers = {"Authorization": f"Bearer {machine_tok}"}
        rid = client.get("/api/install/pending", headers=headers).json()["task"]["record_id"]
        payload = {"record_id": rid, "status": "failed", "exit_code": 1,
                   "log_lines": ["boom"], "failure_reason": "install script exit code 1"}
        assert client.post("/api/install/report", json=payload, headers=headers).status_code == 200
        assert _host_row(hid)[6] == 1
        # replay the same terminal report: no second deduction
        assert client.post("/api/install/report", json=payload, headers=headers).status_code == 200
        assert _host_row(hid)[6] == 1
        assert _record_row(rid)[0] == "failed"

    def test_queue_insert_failure_releases_reserved_slot(self, client, monkeypatch):
        """QA 2026-12-08 Medium：预留后 INSERT 失败必须回扣槽位，否则池容量永久漏计
        （P0 回收只扫 records 表，看不到这条已占位却没有记录的容量）。"""
        _cleanup_tables()
        mcred = _insert_user_credential("rta_machine_rb", "machine-rb", cred_type="pull")
        hid = _insert_host("rb-host", mcred, max_instances=2, current=0)
        ucred = _insert_user_credential("rta_user_rb", "user-rb")
        import src.kernel.crypto as _crypto
        from src.domains.mgmt.routes import install as _ir

        def _boom(_token):
            raise RuntimeError("insert exploded (simulated db failure)")

        monkeypatch.setattr(_crypto, "encrypt", _boom)
        with pytest.raises(RuntimeError):
            _ir._queue_install_record("rollback-user", ucred, "rta_user_rb")
        assert _host_row(hid)[6] == 0  # reservation rolled back

    def test_report_succeeded_writeback(self, client):
        _cleanup_tables()
        machine_tok = "rta_machine_ok"
        mcred = _insert_user_credential(machine_tok, "machine-ok", cred_type="pull")
        hid = _insert_host("ok-host", mcred, max_instances=2)
        user_tok = "rta_user_ok"
        ucred = _insert_user_credential(user_tok, "user-ok")
        _set_current(hid, 1)  # slot reserved at queue time (simulated)
        rid = _insert_record(hid, "ok-user", ucred, user_tok)
        headers = {"Authorization": f"Bearer {machine_tok}"}
        task = client.get("/api/install/pending", headers=headers).json()["task"]
        assert task["record_id"] == rid
        rep = client.post("/api/install/report", json={
            "record_id": rid, "status": "succeeded", "exit_code": 0,
            "log_lines": ["Install OK", "worker registered"]}, headers=headers)
        assert rep.status_code == 200 and rep.json()["ok"] is True
        rec = _record_row(rid)
        assert rec[0] == "succeeded" and rec[4] != ""
        assert _host_row(hid)[6] == 1  # slot kept on success

    def test_report_rejects_bad_status(self, client):
        r = client.post("/api/install/report", json={"record_id": "nonexistent", "status": "weird"},
                        headers={"Authorization": "Bearer rta_x"})
        assert r.status_code == 401 or r.status_code == 400

    def test_pull_401_feeds_runtime_reject_ledger_a9(self, client):
        # A9（QA r14）：pull 链 401 必须进 runtime 同一拒绝台账（#3751 表），
        # 不再与 runtime 鉴权链分叉（无台账行=分叉回归）。
        _cleanup_tables()
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects")
            db.commit()
        r = client.get("/api/install/pending",
                       headers={"Authorization": "Bearer rta_a9notfound"})
        assert r.status_code == 401
        with db_lock:
            c = db.cursor()
            c.execute("SELECT reason, path FROM grape_t_obs_runtime_credential_rejects "
                      "ORDER BY id DESC LIMIT 1")
            row = c.fetchone()
        assert row and row[0] in ("not_found", "inactive"), row
        assert "/api/install/pending" in (row[1] or "")

    def test_report_rejects_running_intermediate(self, client):
        """F1 (REQ-D02/D09): `running` was whitelisted but unreclaimable -- a
        machine reporting it then dying leaked the slot forever. Terminal-only
        contract now rejects it with 400 and never touches finished_at."""
        _cleanup_tables()
        machine_tok = "rta_machine_run"
        mcred = _insert_user_credential(machine_tok, "machine-run", cred_type="pull")
        hid = _insert_host("run-host", mcred, max_instances=2, current=1)
        user_tok = "rta_user_run"
        ucred = _insert_user_credential(user_tok, "user-run")
        rid = _insert_record(hid, "run-user", ucred, user_tok)
        headers = {"Authorization": f"Bearer {machine_tok}"}
        rep = client.post("/api/install/report", json={
            "record_id": rid, "status": "running", "exit_code": 0}, headers=headers)
        assert rep.status_code == 400, rep.text
        rec = _record_row(rid)
        assert rec[0] == "pending"  # untouched
        assert not rec[4]  # finished_at not written for an intermediate status
        assert _host_row(hid)[6] == 1  # slot still held by the live record


class TestDevboxTrigger:

    def test_queue_called_after_credential_generation(self, monkeypatch):
        """devbox.create_devbox_credential queues a record when a healthy host
        exists; queue failure does NOT affect the returned credential."""
        _cleanup_tables()
        machine_tok = "rta_machine_trig"
        mcred = _insert_user_credential(machine_tok, "machine-trig", cred_type="pull")
        _insert_host("trig-host", mcred, max_instances=3)
        from src.domains.mgmt.routes import devbox
        monkeypatch.setattr(devbox, "_relay_base", lambda: "https://relay.test")
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(devbox, "_relay_request", lambda *a, **k: {
            "api_key": "devbox_key123", "id": "rk-9", "name": "grape-x"})
        monkeypatch.setattr(devbox, "_DEVBOX_API_URL", "https://devbox.test")
        _templates = []
        monkeypatch.setattr(
            "src.domains.runtime.agents.sandbox.backends.devbox.DevBoxAdapter.list_templates",
            lambda self, cfg: _templates)
        _made_cred = {"id": 777, "token": "rta_user_trig", "name": "trig-cred", "scope": "user"}
        monkeypatch.setattr("src.domains.mgmt.routes.settings.create_runtime_credential",
                            lambda body, user: _made_cred)
        out = devbox.create_devbox_credential(devbox.DevBoxAutoCredBody(name="t"), user={
            "id": "u1", "username": "trig-user", "role": "user"})
        assert out["install"]["queued"] is True
        assert out["install"]["record_id"]
        assert out["token"] == "rta_user_trig"

    def test_queue_unavailable_keeps_credential(self, monkeypatch):
        """No healthy host -> install.queued=False, credential still returned."""
        _cleanup_tables()
        from src.domains.mgmt.routes import devbox
        monkeypatch.setattr(devbox, "_relay_base", lambda: "https://relay.test")
        monkeypatch.setattr(devbox, "_get_ak_sk", lambda u: ("ak", "sk"))
        monkeypatch.setattr(devbox, "_existing_auto_credential", lambda o: None)
        monkeypatch.setattr(devbox, "_relay_request", lambda *a, **k: {
            "api_key": "devbox_key123", "id": "rk-9", "name": "grape-x"})
        monkeypatch.setattr(
            "src.domains.runtime.agents.sandbox.backends.devbox.DevBoxAdapter.list_templates",
            lambda self, cfg: [])
        _made_cred = {"id": 778, "token": "rta_user_nohost", "name": "nohost-cred", "scope": "user"}
        monkeypatch.setattr("src.domains.mgmt.routes.settings.create_runtime_credential",
                            lambda body, user: _made_cred)
        out = devbox.create_devbox_credential(devbox.DevBoxAutoCredBody(name="t"), user={
            "id": "u1", "username": "trig-user", "role": "user"})
        assert out["install"]["queued"] is False
        assert out["token"] == "rta_user_nohost"
        assert "reason" in out["install"]
