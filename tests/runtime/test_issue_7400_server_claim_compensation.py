"""Issue #7400：900s unclaimed 判死前的服务端定向挑单补偿与 tag 映射空集归因。

覆盖 Spec 验收：
1. 显式池 unclaimed → 服务端投递 bound-claim 身份（task_id + event_seq），任务仍
   queued；目标引擎据此原子认领后进入 running（补偿不代替引擎认领，避免悬空）；
2. selector 显式池同语义；
3. 多主控只一方认领成功（任务已离开 queued 时补偿不覆盖归属）；
4. tag→引擎映射空集归因为 tag_map_empty（capability_mismatch 家族），不落 unclaimed、
   不授予 unclaimed 宽限，并计入 grape_task_pool_tag_empty_total；
4b. selector 轨在物理可达性检查返回 False（池内无该 tag 引擎）时同样按 tag_map_empty
   归因并计数——归因不得停留在仅可达分支；
5. 宽限失败文案两态可辨（授予含 [unclaimed_grace]，用尽含 [unclaimed_grace] exhausted）；
6. auto 绑定不在服务端补偿范围（仍走 claimer 兜底/宽限）；
7. tag_map_empty 在健康分不达标路径（_fail_task_pool_unreachable）同样计数并归因。
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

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


# ===== 1. 显式池 unclaimed → 投递 bound-claim 身份，引擎认领后进入 running =====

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

    # 补偿把 expected 身份投递给目标引擎（本机 claimer / 远端心跳消费）。
    wakes = _take_wake(74001)
    assert wakes, "显式池空闲时应向目标引擎投递 bound claim 请求"
    assert wakes[0]["task_id"] == "t_i7400_claim"
    assert wakes[0]["event_seq"] == EVT_BASE + 1
    assert wakes[0]["tag"] == "coding"

    # 引擎按投递的身份自行 bound claim → 原子认领成功、进入 running。
    claimed = svc.claim_by_tag("coding", 74001,
                               expected_task_id=wakes[0]["task_id"],
                               expected_event_seq=wakes[0]["event_seq"])
    assert claimed and claimed["id"] == "t_i7400_claim"
    status, _rt, _errors, rid, _pool = _row("t_i7400_claim")
    assert status == "running"
    assert int(rid or 0) == 74001


# ===== 2. selector 显式池同语义 =====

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


# ===== 3. 多主控单赢：已被他方认领后补偿不再改写归属 =====

def test_server_claim_compensation_does_not_override_existing_claim(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(74003, tag="coding")
    _mk_engine(74004, tag="coding")
    _mk_task("t_i7400_race", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[74003, 74004], tag="coding", seq=EVT_BASE + 3)

    # 另一主控先以绑定认领赢下任务。
    got = svc.claim_by_tag("coding", 74003, expected_task_id="t_i7400_race",
                           expected_event_seq=EVT_BASE + 3)
    assert got and got["id"] == "t_i7400_race"

    with db_lock:
        won = svc._server_claim_compensation(db.cursor(), "t_i7400_race", "id")

    status, _rt, _errors, rid, _pool = _row("t_i7400_race")
    assert won is True, "任务已离开 queued 时补偿应视为已认领并跳过判死"
    assert status == "running"
    assert int(rid or 0) == 74003, f"补偿不得覆盖已赢的归属，实际 {rid!r}"


# ===== 4. tag→引擎映射空集：tag_map_empty + 指标，不落 unclaimed =====

def test_tag_map_empty_attribution_and_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs

    _healthy(monkeypatch)
    # 池内引擎只有 qa 能力，任务要 coding → 数学空集。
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


# ===== 4b. selector 轨 tag 能力空集：不可达路径同样计数并归因 tag_map_empty =====

def test_selector_tag_map_empty_attribution_and_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs

    _healthy(monkeypatch)
    # selector 池内引擎只有 qa 能力，任务标签 coding → 映射空集。此时
    # _check_pool_selector_reachable 返回 False，归因必须走不可达路径而非可达分支。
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


# ===== 5. 宽限授予/用尽两态可辨，900s/120s 常量不下调 =====

def test_grace_states_distinguishable_and_window_unchanged(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    # 隔离服务端补偿，覆盖宽限两态文案（补偿关闭时仍可回到既有宽限/判死链）。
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


# ===== 6. auto 绑定不在服务端补偿范围 =====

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


# ===== 7. 定向 bound-claim 登记一次性消费 =====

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


# ===== 8. 显式池补偿不受广播开关限制（bound claim 对号入座） =====

def test_explicit_compensation_ignores_broadcast_switch(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    # 广播关闭但仍在显式集合内、有空槽：定向 bound claim 不受开关影响。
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


# ===== 9. 健康分不达标路径同样计数并归因 tag_map_empty =====

def test_tag_map_empty_on_unreachable_path_counts_metric(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.insight import observability as obs
    import src.domains.runtime.engine.health_scorer as hs

    # 健康分不达标 → 走 _fail_task_pool_unreachable / _fail_task_pool_unhealthy 路径，
    # 而非 unclaimed 宽限链；tag 仍为空集，必须同样计数并归因。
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

# ===== 10. worker 消费心跳下发的 wake_claims：自行 bound claim 并进入执行链 =====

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
