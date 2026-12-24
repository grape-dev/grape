"""鍙棰嗗垽瀹氬崟涓€鐪熸簮锛歨alf-open / COALESCE(runtime_id,0) / disk 椤哄簭銆?
devbox 鍏ㄩ摼鏆撮湶涓ゅ琛屼负锛氫换鍔¤ redispatch 鍚?runtime_id 鍙惤 NULL/0锛宑laim-by-tag
鐨?SQL 鍙 ``runtime_id=0``锛圢ULL 琛屾案杩滀笉鏄€欓€夛級锛涘悓涓€寮曟搸鍦?claim_by_tag 琚?``_has_verified_executor`` 鎷掋€佸湪瀹氬悜 claim/閲嶆淳閲屽張琚斁琛岋紝鍙嶄箣浜︾劧銆?``claim_gate`` 鎶婂垽瀹氭敹鏁涗负銆屽悗绔彲鐢ㄦ€?half-open) 鈫?鎵ц鍣?鈫?瀹归噺 鈫?璺敱 鈫?selector
鈫?纾佺洏銆嶏紝涓変釜鍏ュ彛鍏辩敤锛涜繖閲岃鐩栦笁鏉￠獙鏀惰竟鐣屻€?"""
import json
import uuid
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine import service
from src.domains.runtime.engine.claim_gate import (
    engine_claim_block,
    task_block_reason,
    task_claim_block,
)
from src.kernel.session_manager import db, db_lock


def _now():
    return datetime.now(timezone.utc)


def _insert_credential():
    name = f"claimgate-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) VALUES (?,?,?, 'global', '', 'active', ?)",
            (f"h_{name}", name, f"dev-{name}", _now().isoformat()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid, name, backend_status="available", until=None,
                    half=0, healthy=1, probe_status="ok", disk_avail=None):
    until = until or ""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
            "scope, last_seen_at, probe_status, worker_version, backend_status, "
            "circuit_open_until, circuit_fail_count, circuit_half_open) "
            "VALUES (?, ?, 'online', ?, 1, 'global', ?, ?, 'w-claimgate', ?, ?, 1, ?)",
            (cid, name, healthy, _now().isoformat(), probe_status,
             backend_status, until, half))
        rid = c.lastrowid
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, "
            "enabled) VALUES (?, 'all', 5, 50, 1)", (rid,))
        if disk_avail is not None:
            c.execute(
                "UPDATE runtime_credentials SET disk_avail_bytes=?, disk_total_bytes=?, "
                "disk_inode_avail=10000, disk_inode_total=10000, disk_reported_at=?, "
                "disk_pressure_state='' WHERE id=?",
                (int(disk_avail), 10 ** 12, _now().isoformat(), cid))
        db.commit()
    return rid


def _cleanup(cid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:claimgate/%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE credential_id=?)", (cid,))
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _pool_task(rid=None, pool_engine_ids=""):
    return service.enqueue_task(
        agent_session_id=f"sess-claimgate-{uuid.uuid4().hex[:8]}",
        runtime_id=0, prompt="p", issue_id="#1",
        repo_key="gitcode:claimgate/repo", agent_type="qa", skill="qa",
        pool_agent_type="qa", pool_tag="all",
        pool_engine_ids=pool_engine_ids or json.dumps([rid]) if rid else "")


class TestEngineGate:
    def test_unavailable_after_cooldown_is_claimable(self):
        cid = _insert_credential()
        rid = _insert_runtime(
            cid, "codearts-halfopen", backend_status="unavailable",
            until=(_now() - timedelta(seconds=1)).isoformat(), half=0, healthy=0)
        try:
            with db_lock:
                c = db.cursor()
                block = engine_claim_block(c, rid)
            assert block.allowed is True, block
        finally:
            _cleanup(cid)

    def test_unavailable_within_cooldown_is_blocked_with_reason(self):
        cid = _insert_credential()
        rid = _insert_runtime(
            cid, "codearts-cooldown", backend_status="unavailable",
            until=(_now() + timedelta(seconds=120)).isoformat(), healthy=0)
        try:
            with db_lock:
                block = engine_claim_block(db.cursor(), rid)
            assert block.allowed is False, block
            assert block.reason == "backend_unavailable", block
        finally:
            _cleanup(cid)

    def test_unavailable_after_cooldown_claims_real_pool_task(self):
        cid = _insert_credential()
        rid = _insert_runtime(
            cid, "codearts-e2e", backend_status="unavailable",
            until=(_now() + timedelta(seconds=120)).isoformat(), half=0, healthy=0)
        try:
            task_id = _pool_task(rid=rid)
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_tasks SET queue_parked_until=NULL WHERE id=?",
                          (task_id,))
                db.commit()
            assert service.claim_by_tag("all", rid) is None, "鍐峰嵈鏈熷唴涓嶅緱璁ら"
            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE agent_runtimes SET circuit_open_until=?, circuit_half_open=0 "
                    "WHERE id=?",
                    ((_now() - timedelta(seconds=1)).isoformat(), rid))
                db.commit()
            claimed = service.claim_by_tag("all", rid)
            assert claimed and claimed["id"] == task_id, claimed
        finally:
            _cleanup(cid)


class TestPrefetchedSessionCapacity:
    def test_engine_claim_block_uses_prefetched_session_capacity(self, monkeypatch):
        from src.domains.runtime.engine import session_guard
        from src.domains.runtime.engine.claim_gate import runtime_probe_states

        cid = _insert_credential()
        rid = _insert_runtime(cid, "codearts-prefetched")
        try:
            with db_lock:
                c = db.cursor()
                states = runtime_probe_states(c, [rid])
                st = states[rid]
                assert st["session_loaded"] is True
                assert st["capacity_loaded"] is True

            def _unexpected(*_args, **_kwargs):
                raise AssertionError("prefetched session state should not re-query")

            monkeypatch.setattr(session_guard, "session_claim_allowed", _unexpected)
            with db_lock:
                block = engine_claim_block(c, rid, include_worker=False, state=st)
            assert block.allowed is True, block
        finally:
            _cleanup(cid)


class TestTaskGate:
    def test_null_runtime_id_is_pool_claimable(self):
        task = {"id": "t-null", "status": "queued", "runtime_id": None,
                "pool_agent_type": "qa", "pool_engine_ids": "",
                "pool_engine_uids": "", "pool_selector": ""}
        assert task_block_reason(task, 7, allow_broadcast=True).allowed is True
        radio = dict(task, pool_engine_ids=json.dumps([7]))
        assert task_block_reason(radio, 7).allowed is True

    def test_bound_route_mismatch_is_blocked(self):
        task = {"id": "t-bound", "status": "queued", "runtime_id": 9,
                "pool_agent_type": "qa", "pool_engine_ids": "",
                "pool_engine_uids": "", "pool_selector": ""}
        block = task_block_reason(task, 7)
        assert block.allowed is False and block.reason == "route", block

    def test_disk_low_blocks_with_explicit_reason(self):
        task = {"id": "t-disk", "status": "queued", "runtime_id": 0,
                "pool_agent_type": "qa", "pool_engine_ids": json.dumps([7]),
                "pool_engine_uids": "", "pool_selector": ""}
        block = task_block_reason(task, 7, disk_blocked=True)
        assert block.allowed is False and block.reason == "disk", block

    def test_task_claim_block_reads_disk_state_from_credential(self):
        cid = _insert_credential()
        rid = _insert_runtime(cid, "codearts-disk", disk_avail=1024)
        try:
            task = service.enqueue_task(
                agent_session_id=f"sess-disk-{uuid.uuid4().hex[:8]}",
                runtime_id=0, prompt="p", issue_id="#2",
                repo_key="gitcode:claimgate/repo", agent_type="qa", skill="qa",
                pool_agent_type="qa", pool_tag="all",
                pool_engine_ids=json.dumps([rid]))
            with db_lock:
                block = task_claim_block(db.cursor(), rid, task)
            assert block.allowed is False and block.reason == "disk", block
        finally:
            _cleanup(cid)


class TestCandidateSql:
    def test_candidate_sql_treats_null_runtime_id_as_pool(self):
        from src.domains.runtime.engine import service as svc
        with db_lock:
            c = db.cursor()
            sql, _params = svc._claim_candidate_sql(
                "all", "global", "", "", c, "", "", 10)
        assert "COALESCE(runtime_id,0)=0" in sql.replace("t.", ""), sql

    def test_fifo_candidates_treat_null_runtime_id_as_pool(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        captured = {}

        def _fake(cursor, select, where, params, order, active_issue, active_agent,
                  limit, channel):
            captured["where"] = where
            return []

        monkeypatch.setattr(svc, "_paged_active_candidates", _fake)
        with db_lock:
            svc._claim_candidates_fifo(db.cursor(), "all", "global", "", "",
                                       "", 10)
        assert "COALESCE(t.runtime_id,0)=0" in captured["where"], captured["where"]

    def test_missing_runtime_fails_closed(self):
        with db_lock:
            block = engine_claim_block(db.cursor(), 987654321)
        assert block.allowed is False, block
        assert block.reason == "runtime_missing", block

    def test_state_read_error_fails_closed(self):
        class _BadCursor:
            def execute(self, *a, **k):
                raise RuntimeError("db read failed")

        block = engine_claim_block(_BadCursor(), 1)
        assert block.allowed is False, block
        assert block.reason == "runtime_read_error", block


class TestTaskReadFallback:
    def test_task_read_error_fails_closed(self):
        class _BadCursor:
            def execute(self, *a, **k):
                raise RuntimeError("task read failed")

        block = task_claim_block(_BadCursor(), 7, "t-1")
        assert block.allowed is False, block
        assert block.reason == "task_read_error", block

    def test_old_schema_falls_back_to_route_fields(self):
        class _OldSchemaCursor:
            def execute(self, sql, params=()):
                if "pool_selector" in sql or "pool_agent_type" in sql:
                    raise RuntimeError("no such column")
                return self

            def fetchone(self):
                return ("t-old", "queued", 7)

        block = task_claim_block(_OldSchemaCursor(), 7, "t-old")
        assert block.allowed is True, block
