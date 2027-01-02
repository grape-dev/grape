import os
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _insert_credential(name: str = ""):
    name = name or f"cred-490-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
            "VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"hash_{name}", name, f"dev-{name}", _now_iso()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid: int, name: str = ""):
    name = name or f"engine-490-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, installed, status, healthy, scope, last_seen_at, probe_fail_count, probe_last) "
            "VALUES (?, ?, 1, 'online', 1, 'global', ?, 0, '')",
            (cid, name, _now_iso()))
        rid = c.lastrowid
        db.commit()
    return rid, name


def _cleanup(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _probe_state(name: str, cid: int) -> tuple:
    with db_lock:
        row = db.cursor().execute(
            "SELECT probe_fail_count, healthy, probe_last, probe_status "
            "FROM agent_runtimes WHERE name=? AND credential_id=?",
            (name, cid)).fetchone()
    return tuple(row) if row else None


class _FakeRequest:
    headers = {}
    client = None


def _do_heartbeat(probe_results: dict, runtime_ids: list[int], cid: int):
    import asyncio
    from src.domains.runtime.routes.runtime import runtime_heartbeat, HeartbeatBody
    body = HeartbeatBody(runtime_ids=runtime_ids, probe_results=probe_results)
    return asyncio.run(runtime_heartbeat(body, _FakeRequest(), credential_id=cid))



class TestServerProbeIdempotent:

    def test_same_fail_observation_three_heartbeats_only_plus_one(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            last_probe = "2026-10-28T19:00:00+00:00"
            fail = {"status": "fail", "latency": 5.0, "last_probe": last_probe, "error": "timeout"}
            for _ in range(3):
                _do_heartbeat({name: fail}, [rid], cid)
            cnt, healthy, _, status = _probe_state(name, cid)
            assert cnt == 1, f"同一观测重放 3 次应只 +1, got probe_fail_count={cnt}"
            assert healthy == 1, f"单次失败不应摘除 Runtime, got healthy={healthy}"
            assert status == "fail"
        finally:
            _cleanup(cid)

    def test_two_distinct_fail_observations_count_reaches_two_and_unhealthy(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            _do_heartbeat({name: {"status": "fail", "latency": 5.0,
                                  "last_probe": "2026-10-28T19:00:00+00:00", "error": "t1"}}, [rid], cid)
            _do_heartbeat({name: {"status": "fail", "latency": 6.0,
                                  "last_probe": "2026-10-28T19:10:00+00:00", "error": "t2"}}, [rid], cid)
            cnt, healthy, _, status = _probe_state(name, cid)
            assert cnt == 2, f"两条不同失败观测应计数 2, got {cnt}"
            assert healthy == 0, f"连败 2 次应摘除 Runtime, got healthy={healthy}"
            assert status == "fail"
        finally:
            _cleanup(cid)

    def test_new_ok_observation_resets_count_and_restores_health(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            _do_heartbeat({name: {"status": "fail", "latency": 5.0,
                                  "last_probe": "2026-10-28T19:00:00+00:00", "error": "t1"}}, [rid], cid)
            _do_heartbeat({name: {"status": "fail", "latency": 6.0,
                                  "last_probe": "2026-10-28T19:10:00+00:00", "error": "t2"}}, [rid], cid)
            assert _probe_state(name, cid)[1] == 0
            _do_heartbeat({name: {"status": "ok", "latency": 1.2,
                                  "last_probe": "2026-10-28T19:20:00+00:00", "error": ""}}, [rid], cid)
            cnt, healthy, _, status = _probe_state(name, cid)
            assert cnt == 0, f"新 ok 观测应清零计数, got {cnt}"
            assert healthy == 1, f"新 ok 观测应恢复健康, got healthy={healthy}"
            assert status == "ok"
        finally:
            _cleanup(cid)

    def test_replayed_ok_does_not_double_reset(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            ok = {"status": "ok", "latency": 1.2, "last_probe": "2026-10-28T19:00:00+00:00", "error": ""}
            _do_heartbeat({name: ok}, [rid], cid)
            _do_heartbeat({name: ok}, [rid], cid)
            cnt, healthy, plast, status = _probe_state(name, cid)
            assert (cnt, healthy, status) == (0, 1, "ok")
            assert plast == "2026-10-28T19:00:00+00:00"
        finally:
            _cleanup(cid)

    def test_fail_then_replay_same_then_new_fail(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            f1 = {"status": "fail", "latency": 5.0, "last_probe": "2026-10-28T19:00:00+00:00", "error": "t1"}
            _do_heartbeat({name: f1}, [rid], cid)
            _do_heartbeat({name: f1}, [rid], cid)
            _do_heartbeat({name: f1}, [rid], cid)
            assert _probe_state(name, cid) == (1, 1, "2026-10-28T19:00:00+00:00", "fail")
            f2 = {"status": "fail", "latency": 6.0, "last_probe": "2026-10-28T19:10:00+00:00", "error": "t2"}
            _do_heartbeat({name: f2}, [rid], cid)
            assert _probe_state(name, cid) == (2, 0, "2026-10-28T19:10:00+00:00", "fail")
        finally:
            _cleanup(cid)

    def test_legacy_worker_without_last_probe_still_increments(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid)
        try:
            _do_heartbeat({name: {"status": "fail", "latency": 5.0, "error": "t1"}}, [rid], cid)
            _do_heartbeat({name: {"status": "fail", "latency": 6.0, "error": "t2"}}, [rid], cid)
            cnt, healthy, _, status = _probe_state(name, cid)
            assert cnt == 2, f"旧 Worker 无 last_probe 应每条递增, got {cnt}"
            assert healthy == 0
            assert status == "fail"
        finally:
            _cleanup(cid)



class TestWorkerProbeLoopFirstRoundDelay:

    def test_first_round_sleeps_before_probing(self, monkeypatch):
        import types

        import src.domains.runtime.engine.agent as ag

        sleep_calls = []
        probe_calls = []

        class _StopLoop(BaseException):
            pass

        def _fake_sleep(secs):
            sleep_calls.append(secs)
            raise _StopLoop

        def _fake_probe_engine_worker(name, cli):
            probe_calls.append(name)
            return {"status": "ok", "latency": 0.1, "error": ""}

        monkeypatch.setattr(ag, "_time_mod", types.SimpleNamespace(sleep=_fake_sleep))
        monkeypatch.setattr(ag, "_discover_local_runtimes", lambda: [{"name": "fake", "installed": True, "cli_path": ""}])
        monkeypatch.setattr(ag, "_probe_engine_worker", _fake_probe_engine_worker)

        with pytest.raises(_StopLoop):
            ag._worker_probe_loop()

        assert sleep_calls, "首轮应先调用 sleep"
        assert sleep_calls[0] == ag._PROBE_INTERVAL, \
            f"首轮 sleep 应为 _PROBE_INTERVAL={ag._PROBE_INTERVAL}, got {sleep_calls[0]}"
        assert probe_calls == [], "首轮 sleep 前不应执行探测"


class TestHeartbeatFingerprintDedup:

    def test_unchanged_observation_not_resent_after_success(self, monkeypatch):
        import src.domains.runtime.engine.agent as ag

        with ag._worker_probe_lock:
            ag._worker_probe_results.clear()
            ag._worker_probe_results["eng-490"] = {
                "status": "fail", "latency": 5.0,
                "last_probe": "2026-10-28T19:00:00+00:00", "error": "t"}

        monkeypatch.setattr(ag, "_last_sent_probe_fingerprint", {}, raising=False)

        first = ag._collect_worker_probe_results()
        assert "eng-490" in first

        ag._mark_probe_fingerprint_sent(first)

        second = ag._collect_worker_probe_results()
        assert "eng-490" not in second, "未变化的观测不应重发"

        with ag._worker_probe_lock:
            ag._worker_probe_results["eng-490"]["last_probe"] = "2026-10-28T19:10:00+00:00"
        third = ag._collect_worker_probe_results()
        assert "eng-490" in third, "新观测应发送"
