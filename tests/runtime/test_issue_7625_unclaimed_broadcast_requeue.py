"""广播池 unclaimed 宽限用尽的回队退避与服务端挑单行为。

覆盖：
1. 广播池多台空闲引擎 + 无 claimer：硬窗口+宽限后保持 queued 回队/挑单并留 trace。
2. 服务端挑单把任务定向给空闲匹配引擎；引擎 claim 后任务转 running。
3. 无可用引擎/全离线按环境侧口径失败，不误回队。
4. 回队计数达上限后维持封顶退避与告警，不终态判死。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

SID = "is7625"
EVT_BASE = 76250


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i7625%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 76250 AND id < 77000")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 76250 AND runtime_id < 77000")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 76250 AND id < 77000")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i7625%'")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, tag="coding", status="online", healthy=1,
               installed=1, seen=None, max_concurrent=4, cred=0):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes "
                  "(id, name, status, healthy, installed, credential_id, last_seen_at, "
                  "busy_slots, max_concurrent, probe_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (rid, f"eng-{rid}", status, healthy, installed, cred,
                   seen or _iso(0), 0, max_concurrent, "ok"))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                  "VALUES (?,?,4,1)", (rid, tag))
        db.commit()


def _mk_task(tid: str, status: str, *, seq=None, ago=0, pool=None, tag="coding",
             source="scene", isid=SID, runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_engine_ids, pool_engine_source, agent_session_id, issue_session_id, "
            "created_at, agent_type, pool_agent_type, repo_key, event_seq, pending_since, "
            "started_at, errors, attempts, runtime_session_id, prompt, skill_files, "
            "serial_wait_since, no_session_redispatch_count) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, status, runtime_id, tag, json.dumps(pool) if pool else "",
             source, tid + "-sess", isid, _iso(ago), "coding", tag,
             "gitcode:x/7625", seq, None,
             _iso(0) if status in ("running", "dispatched") else None,
             "", 0, "", "test prompt", "{}", None, 0))
        if seq:
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, 'gitcode:x/7625', 'a2a_event', 'running')", (seq,))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, runtime_id, queue_parked_until "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _healthy(monkeypatch):
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)


def _expire_hard_window(tid: str, svc, extra: float = 60):
    """把任务的 900s 计时基线推到窗口外并解除停放，模拟又过一个硬窗口 episode。"""
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET serial_wait_since=?, queue_parked_until=NULL WHERE id=?",
            (_iso(svc._STALE_QUEUED_HARD_THRESHOLD + extra), tid))
        db.commit()


# ===== 1. 广播池空闲无 claimer：宽限用尽 → 回队退避，不判死 =====

def test_broadcast_unclaimed_requeues_with_backoff_instead_of_failing(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.local_claimer as lc

    _healthy(monkeypatch)
    _mk_engine(76251)
    _mk_task("t_i7625_requeue", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76251], seq=EVT_BASE + 1)

    _wake_calls = []
    monkeypatch.setattr(lc, "request_claim_now",
                        lambda: _wake_calls.append(1) or True, raising=False)

    svc._check_stale_queued_tasks()
    assert _row("t_i7625_requeue")[0] == "queued", "首次硬窗口命中应先授一次宽限"

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _park = _row("t_i7625_requeue")
    assert status == "queued", f"广播池宽限用尽应回队而非判死，实际 {status}"
    assert "unclaimed_requeue=1;" in (errors or ""), f"必须记录回队计数，实际 {errors!r}"
    assert "[unclaimed_grace]" in (errors or ""), "必须记录 [unclaimed_grace] trace"
    assert _park, "回队应设置退避停放时间，给广播 claimer 一次轮询机会"
    assert _wake_calls, "回队时应主动触发 claim 拉取"


# ===== 2. 越过一次回队后服务端挑单：定向空闲匹配引擎，任务可被 claim 转 running =====

def test_broadcast_unclaimed_server_pick_targets_idle_engine(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(76252)
    _mk_task("t_i7625_pick", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76252], seq=EVT_BASE + 2)

    svc._check_stale_queued_tasks()  # 授宽限
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()  # 第一次宽限用尽 → 回队 count=1
    assert "unclaimed_requeue=1;" in (_row("t_i7625_pick")[2] or "")

    _expire_hard_window("t_i7625_pick", svc)
    svc._check_stale_queued_tasks()  # 新 episode 再授宽限
    svc._check_stale_queued_tasks()  # 宽限用尽 → 达阈值 → 服务端挑单

    status, _rt, errors, rid, _park = _row("t_i7625_pick")
    assert status == "queued", f"服务端挑单后任务应保持 queued 待引擎领取，实际 {status}"
    assert int(rid or 0) == 76252, f"应定向到空闲匹配引擎，实际 runtime_id={rid}"
    assert "unclaimed_server_pick=76252;" in (errors or ""), (
        f"必须记录服务端挑单 trace，实际 {errors!r}")

    got = svc.claim(76252)
    assert got and got["id"] == "t_i7625_pick", f"定向后引擎应能 claim 领取，实际 {got!r}"
    assert _row("t_i7625_pick")[0] == "running", "领取后应转 running"


# ===== 3. 无可用引擎（能力不匹配）仍按环境侧口径失败，不误回队 =====

def test_broadcast_no_usable_engine_still_fails_not_requeued(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    # 引擎 tag 与任务 tag 不匹配 → capability_mismatch，走既有判死路径，不进入 unclaimed 补偿。
    _mk_engine(76253, tag="other")
    _mk_task("t_i7625_offline", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76253], seq=EVT_BASE + 3)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, _park = _row("t_i7625_offline")
    assert status == "failed", f"无可用引擎应判死而非回队，实际 {status}"
    assert "unclaimed_requeue=" not in (errors or ""), "无可用引擎不得写回队标记"


# ===== 4. 回队计数达上限后维持封顶退避，不终态判死 =====

def test_broadcast_unclaimed_caps_attempts_without_failing(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(76254)
    _mk_task("t_i7625_cap", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76254], seq=EVT_BASE + 4)

    monkeypatch.setattr(svc, "_UNCLAIMED_REQUEUE_MAX", 1)
    svc._check_stale_queued_tasks()  # 授宽限
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()  # 回队 count=1

    _expire_hard_window("t_i7625_cap", svc)
    svc._check_stale_queued_tasks()  # 新 episode 再授宽限
    svc._check_stale_queued_tasks()  # count 已封顶 → 继续回队而非判死

    status, passed, errors, rid, park = _row("t_i7625_cap")
    assert status == "queued", f"广播池 unclaimed 达计数上限仍应回队而非判死，实际 {status}"
    assert rid == 0, f"回队任务应留在广播池，实际 runtime_id={rid}"
    assert park, "封顶回队仍应设置退避停放"
    assert "unclaimed_requeue=1;" in (errors or ""), (
        f"计数应封顶在 1，实际 {errors!r}")


# ===== 5. 广播池多台空闲引擎（含 134 台规模）仍回队并记录可见性诊断 =====

def test_broadcast_unclaimed_many_idle_engines_requeues(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _pool = [76301 + i for i in range(134)]
    for _rid in _pool:
        _mk_engine(_rid)
    _mk_task("t_i7625_many", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=_pool, seq=EVT_BASE + 5)

    svc._check_stale_queued_tasks()
    assert _row("t_i7625_many")[0] == "queued"

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()

    status, passed, errors, rid, park = _row("t_i7625_many")
    assert status == "queued", f"多台空闲无 claimer 不得判死，实际 {status}"
    assert "[unclaimed_grace]" in (errors or ""), "必须记录 trace"
    assert "134 台空闲引擎" in (errors or ""), (
        f"诊断应体现池内空闲引擎数量，实际 {errors!r}")
    assert park, "应设置退避停放"


# ===== 6. 无可用引擎（全离线）按环境侧口径失败，不误回队 =====

def test_broadcast_all_offline_engines_use_env_path_not_requeue(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _healthy(monkeypatch)
    _mk_engine(76257, status="offline", cred=77625)
    _mk_task("t_i7625_offline", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76257], seq=EVT_BASE + 6)

    svc._check_stale_queued_tasks()

    status, _rt, errors, _rid, park = _row("t_i7625_offline")
    assert status == "queued", f"全离线启发式走既有瞬时重试流程，实际 {status}"
    assert park, "全离线应按瞬时不可达停放退避"
    assert "DISPATCH_TRANSIENT_RETRY" in (errors or ""), (
        f"应走既有瞬时不可达重试口径，实际 errors={errors!r}")
    assert "unclaimed_requeue=" not in (errors or ""), "全离线不得走广播池回队"


# ===== 7. 服务端挑单后目标引擎未领取：下个宽限周期轮换到下一空闲候选 =====

def test_server_pick_rotates_when_chosen_engine_never_claims(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.local_claimer as lc

    _healthy(monkeypatch)
    _wake_calls = []
    monkeypatch.setattr(lc, "request_claim_now",
                        lambda: _wake_calls.append(1) or True, raising=False)
    _mk_engine(76255)
    _mk_engine(76256)
    _mk_task("t_i7625_rotate", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76255, 76256], seq=EVT_BASE + 7)

    svc._check_stale_queued_tasks()  # 首轮授宽限
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()  # 宽限用尽 → 第 1 次回队

    _expire_hard_window("t_i7625_rotate", svc)
    svc._check_stale_queued_tasks()  # 新 episode 再授宽限
    svc._check_stale_queued_tasks()  # 宽限用尽 → 服务端挑单 76255
    status, _rt, errors, rid, _park = _row("t_i7625_rotate")
    assert status == "queued" and int(rid or 0) == 76255, (
        f"应定向第一台候选，实际 status={status} runtime_id={rid} errors={errors!r}")
    assert _wake_calls, "服务端挑单后必须主动唤醒 claim 拉取"

    _expire_hard_window("t_i7625_rotate", svc)
    svc._check_stale_queued_tasks()  # 定向后新 episode 再授宽限
    svc._check_stale_queued_tasks()  # 宽限用尽 → 标记存在仍应轮换挑单

    status, _rt, errors, rid, _park = _row("t_i7625_rotate")
    assert status == "queued", f"被选引擎未领取不得判死，实际 {status}"
    assert int(rid or 0) == 76256, (
        f"应轮换到下一空闲候选 76256，实际 runtime_id={rid} errors={errors!r}")
    assert "unclaimed_server_pick=76256;" in (errors or "")


# ===== 8. 多主并发写守卫：旧 errors 文本 CAS 失配时拒绝覆盖 =====

def test_broadcast_requeue_cas_rejects_stale_writer():
    from src.domains.runtime.engine import service as svc

    _mk_engine(76258)
    _mk_task("t_i7625_cas", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[76258], seq=EVT_BASE + 8)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET errors='newer-write' WHERE id=?",
                  ("t_i7625_cas",))
        ok = svc._write_broadcast_unclaimed_transition(
            c, "t_i7625_cas", "stale-before", "must-not-overwrite",
            parked_until=None, extra_sets=["runtime_id=?"], extra_params=[76258])
        db.commit()
    assert ok is False, "旧 errors 文本失配时 CAS 必须拒绝写入"
    status, _rt, errors, rid, _park = _row("t_i7625_cas")
    assert errors == "newer-write", f"并发方写入不得被覆盖，实际 {errors!r}"
    assert int(rid or 0) == 0, f"并发失配方不得改路由，实际 runtime_id={rid}"
