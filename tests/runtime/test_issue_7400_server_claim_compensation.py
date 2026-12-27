import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

SID = "is7400"
EVT_BASE = 74000
REPO = "gitcode:x/7400"


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i7400%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 74000 AND id < 74100")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 74000 AND runtime_id < 74100")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 74000 AND id < 74100")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i7400%'")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, tag="coding", cred=0, status="online", healthy=1,
               installed=1, seen=None, max_concurrent=4, broadcast=1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, status, healthy, installed, credential_id, last_seen_at, "
            "busy_slots, max_concurrent, probe_status, broadcast_enabled) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rid, f"eng-{rid}", status, healthy, installed, cred,
             seen or _iso(0), 0, max_concurrent, "ok", broadcast))
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
            "VALUES (?,?,4,1)", (rid, tag))
        db.commit()


def _mk_task(tid: str, *, status="queued", ago=0, pool=None, selector=None,
             tag="coding", source="scene", isid=None, runtime_id=0, seq=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_engine_ids, pool_selector, pool_engine_source, agent_session_id, "
            "issue_session_id, created_at, agent_type, pool_agent_type, repo_key, "
            "event_seq, pending_since, started_at, errors, attempts, runtime_session_id, "
            "prompt, skill_files, serial_wait_since, no_session_redispatch_count) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, status, runtime_id, tag,
             json.dumps(pool) if pool else "",
             json.dumps(selector) if selector else "",
             source, (isid or tid) + "-sess", isid or SID, _iso(ago),
             tag, tag, REPO, seq, None,
             _iso(0) if status in ("running", "dispatched") else None,
             "", 0, "", "test prompt", "{}", None, 0))
        if seq:
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, ?, 'a2a_event', 'running')", (seq, REPO))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, runtime_id, pool_engine_ids FROM agent_tasks "
            "WHERE id=?", (tid,)).fetchone()


def _healthy(monkeypatch):
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)


def _take_wake(rid: int) -> list[dict]:
    from src.domains.runtime.engine import local_claimer as lc
    return lc.take_directed_wake([rid])



def test_explicit_pool_unclaimed_delivers_bound_claim(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(74001, tag="coding")
    _mk_task("t_i7400_claim", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74001], tag="coding", seq=EVT_BASE + 1)

    svc._check_stale_queued_tasks()

    status, _rt, _errors, rid, _pool = _row("t_i7400_claim")
    assert status == "queued", (
        f"服务端补偿不得代替引擎认领（认领后无执行器会悬空），实际 {status}")
    assert int(rid or 0) == 0

    wakes = _take_wake(74001)
    assert wakes, "显式池空闲时应向目标引擎投递 bound claim 请求"
    assert wakes[0]["task_id"] == "t_i7400_claim"
    assert wakes[0]["event_seq"] == EVT_BASE + 1
    assert wakes[0]["tag"] == "coding"

    claimed = svc.claim_by_tag("coding", 74001,
                               expected_task_id=wakes[0]["task_id"],
                               expected_event_seq=wakes[0]["event_seq"])
    assert claimed and claimed["id"] == "t_i7400_claim"
    status, _rt, _errors, rid, _pool = _row("t_i7400_claim")
    assert status == "running"
    assert int(rid or 0) == 74001



def test_selector_pool_unclaimed_delivers_bound_claim(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    _healthy(monkeypatch)
    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    _mk_engine(74002, tag="coding")
    _mk_task("t_i7400_sel", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             selector={"tags": ["coding"]}, tag="coding", seq=EVT_BASE + 2)

    svc._check_stale_queued_tasks()

    status, _rt, _errors, _rid, _pool = _row("t_i7400_sel")
    assert status == "queued", f"selector 补偿不得代替引擎认领，实际 {status}"
    wakes = _take_wake(74002)
    assert wakes and wakes[0]["task_id"] == "t_i7400_sel"
    assert wakes[0]["event_seq"] == EVT_BASE + 2



def test_server_claim_compensation_does_not_override_existing_claim(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(74003, tag="coding")
    _mk_engine(74004, tag="coding")
    _mk_task("t_i7400_race", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74003, 74004], tag="coding", seq=EVT_BASE + 3)

    got = svc.claim_by_tag("coding", 74003, expected_task_id="t_i7400_race",
                           expected_event_seq=EVT_BASE + 3)
    assert got and got["id"] == "t_i7400_race"

    with db_lock:
        won = svc._server_claim_compensation(db.cursor(), "t_i7400_race", "id")

    status, _rt, _errors, rid, _pool = _row("t_i7400_race")
    assert won is True, "任务已离开 queued 时补偿应视为已认领并跳过判死"
    assert status == "running"
    assert int(rid or 0) == 74003, f"补偿不得覆盖已赢的归属，实际 {rid!r}"



def test_tag_map_empty_attribution_and_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs

    _healthy(monkeypatch)
    _mk_engine(74005, tag="qa")
    _mk_task("t_i7400_tag_empty", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74005], tag="coding", seq=EVT_BASE + 4)

    with db_lock:
        bucket = svc._classify_unclaimed_reason(
            db.cursor(), [74005], "coding", repo_key=REPO)
    assert bucket == "tag_map_empty", f"无该 tag 引擎应归 tag_map_empty，实际 {bucket}"

    labels = {"pool_tag": "coding", "repo_key": REPO, "reason": "tag_map_empty"}
    before = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _pool = _row("t_i7400_tag_empty")
    msg = errors or ""
    assert status == "failed"
    assert "tag_map_empty" in msg, f"失败原因应归因为 tag_map_empty，实际 {msg!r}"
    assert svc._UNCLAIMED_GRACE_MARKER not in msg, "映射空集不得进入 unclaimed 宽限"
    after = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0
    assert after == before + 1, (
        f"tag_empty 指标应自增一次，before={before} after={after}")



def test_selector_tag_map_empty_attribution_and_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs

    _healthy(monkeypatch)
    _mk_engine(74011, tag="qa")
    _mk_task("t_i7400_sel_tag_empty", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             selector={"tags": ["qa"]}, tag="coding", seq=EVT_BASE + 10)

    labels = {"pool_tag": "coding", "repo_key": REPO, "reason": "tag_map_empty"}
    before = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _pool = _row("t_i7400_sel_tag_empty")
    assert status == "failed"
    assert "tag_map_empty" in (errors or ""), (
        f"selector 映射空集应归因 tag_map_empty，实际 {errors!r}")
    assert svc._UNCLAIMED_GRACE_MARKER not in (errors or ""), "映射空集不得进入 unclaimed 宽限"
    after = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0
    assert after == before + 1, (
        f"selector tag_empty 指标应自增一次，before={before} after={after}")



def test_grace_states_distinguishable_and_window_unchanged(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False)
    _mk_engine(74006, tag="coding")
    _mk_task("t_i7400_grace", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74006], tag="coding", seq=EVT_BASE + 5)

    svc._check_stale_queued_tasks()
    _status, _rt, errors, _rid, _pool = _row("t_i7400_grace")
    assert "[unclaimed_grace]" in (errors or "")
    assert "exhausted" not in (errors or ""), "授予态不得提前出现 exhausted"

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    _status, _rt, errors, _rid, _pool = _row("t_i7400_grace")
    assert "[unclaimed_grace]" in (errors or "")
    assert "exhausted" in (errors or ""), "用尽态必须显式标记 exhausted"

    assert int(os.environ.get("HEALTH_STALE_QUEUED_HARD_THRESHOLD", "900")) == 900
    assert int(os.environ.get("HEALTH_STALE_QUEUED_GRACE_SECONDS", "120")) == 120



def test_auto_pool_not_server_compensated(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(74007, tag="coding")
    _mk_task("t_i7400_auto", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74007], tag="coding", source="auto", seq=EVT_BASE + 6)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _pool = _row("t_i7400_auto")
    assert status == "queued", f"auto 绑定不应由服务端投递 bound claim，实际 {status}"
    assert svc._UNCLAIMED_GRACE_MARKER in (errors or ""), "auto 绑定应走既有宽限链"
    assert _take_wake(74007) == [], "auto 绑定不发生定向 bound claim"



def test_directed_wake_registry_roundtrip():
    from src.domains.runtime.engine import local_claimer as lc

    lc.request_bound_claim_for_runtime(74008, "t_i7400_wake", 123, tag="qa")
    got = lc.take_directed_wake([74008])
    assert len(got) == 1
    assert got[0]["runtime_id"] == 74008
    assert got[0]["task_id"] == "t_i7400_wake"
    assert got[0]["event_seq"] == 123
    assert got[0]["tag"] == "qa"
    assert lc.take_directed_wake([74008]) == [], "同一唤醒只应下发一次"



def test_explicit_compensation_ignores_broadcast_switch(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(74009, tag="coding", broadcast=0)
    _mk_task("t_i7400_off", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74009], tag="coding", seq=EVT_BASE + 7)

    with db_lock:
        won = svc._server_claim_compensation(db.cursor(), "t_i7400_off", "id")
    assert won is False, "投递唤醒不等于已认领（任务仍 queued）"

    wakes = _take_wake(74009)
    assert wakes and wakes[0]["task_id"] == "t_i7400_off", (
        "显式集合内广播关闭引擎应收到定向 bound claim 请求")
    claimed = svc.claim_by_tag("coding", 74009,
                               expected_task_id=wakes[0]["task_id"],
                               expected_event_seq=wakes[0]["event_seq"])
    assert claimed and claimed["id"] == "t_i7400_off", (
        "bound claim 不受引擎广播开关限制，应能认领成功")
    status, _rt, _errors, rid, _pool = _row("t_i7400_off")
    assert status == "running"
    assert int(rid or 0) == 74009



def test_tag_map_empty_on_unreachable_path_counts_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs
    import src.domains.runtime.engine.health_scorer as hs

    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: False, raising=False)
    _mk_engine(74010, tag="qa", healthy=1)
    _mk_task("t_i7400_unreach_empty", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74010], tag="coding", seq=EVT_BASE + 8)

    labels = {"pool_tag": "coding", "repo_key": REPO, "reason": "tag_map_empty"}
    before = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _pool = _row("t_i7400_unreach_empty")
    assert status == "failed"
    assert "tag_map_empty" in (errors or ""), f"应按 tag_map_empty 归因，实际 {errors!r}"
    after = obs.registry.get_sample_value("grape_task_pool_tag_empty_total", labels) or 0
    assert after == before + 1, f"tag_empty 指标应自增一次，before={before} after={after}"


class TestWorkerDirectedBoundClaim:
    def test_heartbeat_wake_claims_trigger_bound_claim_and_execution(self):
        from src.domains.runtime.engine import agent as agent_mod

        class Client:
            token = "rta_test7400"
            last_http_error = None

            def __init__(self):
                self.heartbeat_calls = 0
                self.bound_calls = []

            async def probe_tags(self, rid):
                return [], ""

            async def get_tags(self, rid):
                return []

            async def claim_by_tag(self, rid, tag, **kw):
                return None

            async def claim(self, rid, **kw):
                return None

            async def claim_by_tag_bound(self, rid, tag, expected_task_id=None,
                                         expected_event_seq=None, **kw):
                self.bound_calls.append((rid, tag, expected_task_id, expected_event_seq))
                return {"task": {
                    "id": expected_task_id, "event_seq": expected_event_seq,
                    "agent_session_id": "sess-wake", "issue_session_id": "is-wake",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "repo_key": "test:7400", "agent_type": "coding", "skill": "",
                    "event_type": "a2a_event"}}

            async def claim_bound(self, rid, expected_task_id=None,
                                  expected_event_seq=None, **kw):
                return await self.claim_by_tag_bound(
                    rid, "", expected_task_id=expected_task_id,
                    expected_event_seq=expected_event_seq, **kw)

            async def heartbeat(self, runtime_ids, **kw):
                self.heartbeat_calls += 1
                if self.heartbeat_calls == 1:
                    return {"status": "ok", "cancelled_tasks": [], "wake_claims": [{
                        "runtime_id": 4, "task_id": "t_i7400_wake",
                        "event_seq": EVT_BASE + 9, "tag": "coding"}]}
                return {"status": "ok", "cancelled_tasks": []}

            async def task_start(self, tid, **kw):
                return {"status": "ok"}

            async def reset_session(self):
                pass

            def heartbeat_offline(self, threshold=3):
                return False

            async def get_task_state(self, tid):
                return ""

        client = Client()
        executed = []

        async def _exec(_c, t, _e):
            executed.append(t.get("id"))

        async def _drive():
            task = asyncio.ensure_future(agent_mod._run_loop(
                client, [4], poll_interval=0.01, heartbeat_interval=0.01,
                max_concurrent=4, engine_by_rid={4: "opencode"},
                installed=[{"name": "opencode", "installed": True, "version": "1.0",
                            "cli_path": "/bin/x"}],
                device_name="dev-7400", _test_execute=_exec))
            await asyncio.sleep(0.4)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        asyncio.run(_drive())

        assert client.bound_calls, "worker 应消费心跳 wake_claims 并执行 bound claim"
        assert client.bound_calls[0][0] == 4
        assert client.bound_calls[0][1] == "coding"
        assert client.bound_calls[0][2] == "t_i7400_wake"
        assert client.bound_calls[0][3] == EVT_BASE + 9
        assert executed == ["t_i7400_wake"], "bound claim 后必须进入执行链，不能停在已认领"
