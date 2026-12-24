"""Issue #3635：排队/认领判死治本——900s 硬超时与 600s 无会话超时都先核查占槽与可认领性。

覆盖 Spec 验收：
1. 同 issue_session 存在 running 兄弟、排队兄弟已等 3600s → 不判死，result_text 含
   waiting_serialized_session=<holder>。
2. 同会话无兄弟、池内可达但无人认领 → 900s 判死，文案为「未被认领」而非笼统排队超时。
3. 同会话查询条件与 claim SQL 单一来源（`_session_serial_conds` / `_session_serial_guard_sql`），
   且有行为/源级断言。
4. 600s「认领后无会话」自动重派一次（限 1 次、审计留痕），重派仍无会话才终态。
"""
import inspect
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

SID = "is3635"
EVT_BASE = 36350


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i3635%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (EVT_BASE, EVT_BASE + 100))
            c.execute("DELETE FROM agent_runtimes WHERE id >= 36350 AND id < 36400")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 36350 AND runtime_id < 36400")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 36350 AND id < 36400")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i3635%'")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, tag="all", name=None, cred=0, status="online",
               healthy=1, installed=1, seen=None, max_concurrent=4, busy=0):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes "
                  "(id, name, status, healthy, installed, credential_id, last_seen_at, "
                  "busy_slots, max_concurrent, probe_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (rid, name or f"eng-{rid}", status, healthy, installed, cred,
                   seen or _iso(0), busy, max_concurrent, "ok"))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                  "VALUES (?,?,4,1)", (rid, tag))
        db.commit()


def _mk_task(tid: str, status: str, *, seq=None, ago=0, pool=None, tag="coding",
             source="scene", isid=SID, asid=None, runtime_id=0, pending_since=None,
             errors="", attempts=0, serial_wait_since=None, redispatch_count=0):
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
             source, asid if asid is not None else (tid + "-sess"), isid,
             _iso(ago), "coding", tag, "gitcode:x/3635", seq, pending_since,
             _iso(0) if status in ("running", "dispatched") else None,
             errors, attempts, "", "test prompt", "{}", serial_wait_since,
             redispatch_count))
        if seq:
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (?, 'gitcode:x/3635', 'a2a_event', 'running')", (seq,))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, attempts, started_at, pending_since, "
            "runtime_id, no_session_redispatch_count, serial_wait_since, pool_engine_ids, "
            "pool_engine_source FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _event(seq: int):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM events WHERE seq=?", (seq,)).fetchone()


# ===== 1. 同会话兄弟占槽 → 不判死，记 waiting_serialized_session =====

def test_sibling_running_skips_judgement_at_3600s(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36351)
    _mk_task("t_i3635_holder", "running", ago=5, isid=SID)
    _mk_task("t_i3635_sib", "queued", ago=3600, pool=[36351], isid=SID, seq=EVT_BASE + 1)

    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i3635_sib")
    assert status == "queued", f"同会话兄弟仍在跑，排队兄弟不得判死，实际 {status}"
    assert "waiting_serialized_session=t_i3635_holder" in (result_text or ""), (
        f"必须留下占槽审计，实际 result_text={result_text!r}")


# ===== 2. 无兄弟、池内可达但无人认领 → 900s 判死，文案为「未被认领」 =====

def test_reachable_pool_unclaimed_at_hard_window(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    # 隔离 #7400 服务端补偿，覆盖宽限→判死链。
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)

    _mk_engine(36352)
    _mk_task("t_i3635_idle", "queued", ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60,
             pool=[36352], isid=SID + "-idle", seq=EVT_BASE + 2)

    # Issue #5360：硬窗口命中 unclaimed 时先给一次宽限（空闲引擎存在），不立即判死。
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_idle")[0] == "queued", "unclaimed 应先给一次宽限再判死"
    assert svc._UNCLAIMED_GRACE_MARKER in (_row("t_i3635_idle")[2] or ""), (
        "授予宽限必须留下持久化标记")

    # 宽限用尽仍无人认领 → 才判死，文案明确且不误报不可达。
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i3635_idle")
    msg = (result_text or "") + (errors or "")
    assert status == "failed", f"宽限用尽仍无人认领应判死，实际 {status}"
    assert "未被认领" in msg, f"文案必须为『未被认领』，实际: {msg}"
    assert "全部不可达" not in msg, f"可达引擎不得被误报为不可达，实际: {msg}"


def test_hard_window_waits_before_expiry(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36353)
    _mk_task("t_i3635_wait", "queued", ago=svc._STALE_QUEUED_THRESHOLD + 30,
             pool=[36353], isid=SID + "-wait", seq=EVT_BASE + 3)

    svc._check_stale_queued_tasks()
    assert _row("t_i3635_wait")[0] == "queued", "硬窗口内应继续等待"


# ===== 3. 同会话查询与 claim SQL 单一来源 =====

def test_claim_and_judgement_share_one_session_source():
    from src.domains.runtime.engine import service as svc

    guard_src = inspect.getsource(svc._session_serial_guard_sql)
    assert "_session_serial_conds" in guard_src, "claim SQL 必须复用单一来源条件"
    holder_src = inspect.getsource(svc._session_serial_holder)
    assert "_session_serial_conds" in holder_src, "判死前核查必须复用同一条件"
    claim_src = inspect.getsource(svc.claim_by_tag)
    # 2026-11-30：候选 SQL 收敛到 _claim_candidate_sql（锁外枚举与锁内 bound 校验共用），
    # 串行槽条件仍必须来自公共 helper，故按调用链校验。
    cand_src = inspect.getsource(svc._claim_candidate_sql)
    assert "_session_serial_guard_sql" in cand_src, "候选 SQL 必须走公共 helper"
    assert "_claim_candidate_sql" in claim_src, "claim_by_tag 必须经 _claim_candidate_sql 构建候选 SQL"
    assert "NOT EXISTS (SELECT 1 FROM agent_tasks a2" not in claim_src, (
        "claim_by_tag 不得再保留手工复制的 NOT EXISTS 串行槽 SQL")

    cond = svc._session_serial_conds("t", "a2")
    assert "t.issue_session_id != ''" in cond
    assert "a2.issue_session_id = t.issue_session_id" in cond
    assert "a2.agent_session_id = t.agent_session_id" in cond


def test_claim_uses_session_serial_helper():
    """claim() 的串行槽判定必须与判死侧同源，不得再手工复制 NOT EXISTS SQL。"""
    from src.domains.runtime.engine import service as svc

    claim_src = inspect.getsource(svc.claim)
    assert "_session_serial_guard_sql" in claim_src, "claim 必须复用串行槽公共 helper"
    assert "NOT EXISTS (SELECT 1 FROM agent_tasks a2" not in claim_src, (
        "claim 不得保留手工复制的 NOT EXISTS 串行槽 SQL")


def test_claim_blocked_by_running_sibling_then_allowed(monkeypatch):
    """真实 claim 行为：兄弟 running → 认领不到；兄弟终态 → 可认领。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36357, tag="coding")
    _mk_task("t_i3635_c_hold", "running", ago=5, isid=SID + "-realclaim")
    _mk_task("t_i3635_c_next", "queued", ago=5, pool=[36357], tag="coding",
             isid=SID + "-realclaim", runtime_id=36357, seq=EVT_BASE + 7)

    assert svc.claim(36357) is None, "同会话兄弟 running 时不得认领排队兄弟"

    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status='completed' WHERE id='t_i3635_c_hold'")
        db.commit()

    got = svc.claim(36357)
    assert got and got["id"] == "t_i3635_c_next", (
        f"兄弟终态后应可认领，实际 {got!r}")


def test_sibling_terminal_resets_hard_window(monkeypatch):
    """占槽命中会重置计时基线：兄弟终态后仍给满 900s，不得用原始 created_at 立即判死。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)

    _mk_engine(36356)
    _mk_task("t_i3635_hold3", "running", ago=5, isid=SID + "-reset")
    _mk_task("t_i3635_sib3", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 3600,
             pool=[36356], isid=SID + "-reset", seq=EVT_BASE + 6)

    # 第一轮：兄弟占槽 → 跳过并写专用计时基线 serial_wait_since（created_at 保持原值 3600s+）
    svc._check_stale_queued_tasks()
    _r0 = _row("t_i3635_sib3")
    assert _r0[0] == "queued"
    from src.domains.runtime.engine.health import parse_dt as _pdt
    assert _pdt(_r0[8]) and abs(_pdt(_r0[8]) - datetime.now(timezone.utc).timestamp()) < 60, (
        f"占槽命中必须写专用计时基线 serial_wait_since，实际 {_r0[8]!r}")
    with db_lock:
        _ca = db.cursor().execute(
            "SELECT created_at FROM agent_tasks WHERE id='t_i3635_sib3'"
        ).fetchone()[0]
    assert _pdt(_ca) and _pdt(_ca) < datetime.now(timezone.utc).timestamp() - 3000, (
        f"占槽命中不得改写 created_at（FIFO/年龄语义），实际 {_ca!r}")

    # 兄弟终态；模拟重置基线后已过 500s（低于 900s 硬窗口）→ 不得判死
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE id='t_i3635_hold3'")
        c.execute("UPDATE agent_tasks SET serial_wait_since=? WHERE id='t_i3635_sib3'",
                  (_iso(500),))
        db.commit()
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_sib3")[0] == "queued", (
        "兄弟终态后应重新给满 900s 硬窗口，不得立即判死")

    # 从重置基线起超过 900s 仍无人认领 → 先给一次宽限（Issue #5360），宽限用尽才判死
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id='t_i3635_sib3'",
            (_iso(svc._STALE_QUEUED_HARD_THRESHOLD + 60),))
        db.commit()
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_sib3")[0] == "queued", "硬窗口命中 unclaimed 应先给一次宽限"
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_sib3")[0] == "failed", "宽限用尽仍无人认领应判死"


def test_scope_ruler_uses_has_user_id_not_numeric():
    """D105：user_id 为 TEXT/UUID，scope 判定必须走 has_user_id，禁止数值比较。"""
    from src.domains.runtime.engine import service as svc

    src = inspect.getsource(svc._engine_scope_ok)
    assert "has_user_id(task_user_id)" in src
    assert "task_user_id > 0" not in src


def test_pool_unreachable_classifier_uuid_user_scope(monkeypatch):
    """UUID user_id + user-scope 不匹配 → scope_mismatch（不得因 TypeError 被归 offline）。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO runtime_credentials "
                  "(id, token_hash, name, scope, owner_name) VALUES (?,?,?,?,?)",
                  (36358, "hash-36358", "cred-36358", "user", "someone-else"))
        db.commit()
    _mk_engine(36359, tag="coding", cred=36358)

    uuid_uid = "6a70466321cf962857499629"
    with db_lock:
        buckets = svc._classify_pool_unreachable_reasons(
            db.cursor(), [36359], "coding", repo_key="gitcode:x/3635",
            task_user_id=uuid_uid)
    assert buckets["scope_mismatch"] == ["eng-36359"], (
        f"UUID user_id 下 scope 不匹配必须归类 scope_mismatch，实际 {buckets}")
    assert buckets["offline"] == [], f"不得因数值比较异常误归 offline，实际 {buckets}"


def test_passing_engine_never_classified_offline(monkeypatch):
    """所有尺子都通过的引擎不得被兜底归 offline（无 tag 时归 no_tag）。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36360, tag="coding")
    with db_lock:
        buckets = svc._classify_pool_unreachable_reasons(
            db.cursor(), [36360], "coding", repo_key="gitcode:x/3635")
    assert buckets["offline"] == [], f"通过健康/probe/scope 的引擎不得标离线，实际 {buckets}"
    assert buckets["unclassified"] == ["eng-36360"], (
        f"全通过的引擎应归 unclassified（防御分类漏网），实际 {buckets}")


def test_backend_degraded_bucket_not_offline(monkeypatch):
    """后端 claim_allowed 拒绝 → 归 backend_degraded，不得标 offline / unclaimed。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.backend_health as bh

    monkeypatch.setattr(bh, "claim_allowed", lambda *a, **kw: False)
    _mk_engine(36362, tag="coding")
    with db_lock:
        c = db.cursor()
        buckets = svc._classify_pool_unreachable_reasons(
            c, [36362], "coding", repo_key="gitcode:x/3635")
        reason = svc._classify_unclaimed_reason(
            c, [36362], "coding", repo_key="gitcode:x/3635")
    assert buckets["backend_degraded"] == ["eng-36362"], (
        f"后端降级引擎应归 backend_degraded，实际 {buckets}")
    assert buckets["offline"] == [], f"后端降级不得标离线，实际 {buckets}"
    assert reason == "backend_degraded", f"无人认领归因应为 backend_degraded，实际 {reason}"


def test_session_holder_query_matches_claim_semantics(monkeypatch):
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36354, tag="coding")
    _mk_task("t_i3635_mate", "running", ago=5, isid=SID + "-claim")
    _mk_task("t_i3635_next", "queued", ago=5, pool=[36354], tag="coding",
             isid=SID + "-claim", seq=EVT_BASE + 4)

    with db_lock:
        c = db.cursor()
        assert svc._session_serial_holder(c, "t_i3635_next") == "t_i3635_mate"

    # 兄弟终态后不再占槽，任务可（由 claim 路径）认领
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status='completed' WHERE id='t_i3635_mate'")
        db.commit()
    with db_lock:
        c = db.cursor()
        assert svc._session_serial_holder(c, "t_i3635_next") == ""


def test_requeue_old_task_gets_full_hard_window(monkeypatch):
    """旧任务经 requeue_task 回 queued 后仍获完整 900s，不得用陈旧 created_at 立即判死。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)

    _mk_engine(36370, tag="coding")
    _mk_task("t_i3635_req", "dispatched", ago=7200, pool=[36370], tag="coding",
             isid=SID + "-requeue", runtime_id=36370, seq=EVT_BASE + 20)

    assert svc.requeue_task("t_i3635_req") is True
    _r = _row("t_i3635_req")
    assert _r[0] == "queued"
    from src.domains.runtime.engine.health import parse_dt as _pdt
    assert _pdt(_r[8]) and abs(_pdt(_r[8]) - datetime.now(timezone.utc).timestamp()) < 60, (
        f"回炉必须刷新专用计时基线 serial_wait_since，实际 {_r[8]!r}")

    # 回炉后下一轮 sweep：created_at 已是 7200s 前，但基线刚刷新 → 不得判死
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_req")[0] == "queued", (
        "旧任务回炉后应重新获得完整 900s，不得被陈旧 created_at 立即误判死")

    # 从刷新后的基线起超过 900s 仍无人认领 → 先给一次宽限（Issue #5360），宽限用尽才判死
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id='t_i3635_req'",
            (_iso(svc._STALE_QUEUED_HARD_THRESHOLD + 60),))
        db.commit()
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_req")[0] == "queued", "硬窗口命中 unclaimed 应先给一次宽限"
    svc._check_stale_queued_tasks()
    assert _row("t_i3635_req")[0] == "failed", "宽限用尽仍无人认领应判死"


def test_reap_stale_runtime_old_task_gets_full_hard_window(monkeypatch):
    """旧任务经 reap_stale_runtimes 回 queued 后仍获完整 900s，不得立即判死。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    # 36371 心跳过期将被 reap（credential_id>0 才纳入 reap 扫描）；36372 健康，作为回炉后可认领的池
    _mk_engine(36371, tag="coding", seen=_iso(7200), cred=36371)
    _mk_engine(36372, tag="coding")
    _mk_task("t_i3635_reap", "dispatched", ago=7200, pool=[36372], tag="coding",
             isid=SID + "-reap", runtime_id=36371, seq=EVT_BASE + 21)

    svc.reap_stale_runtimes()
    _r = _row("t_i3635_reap")
    assert _r[0] == "queued", f"reap 应把旧 dispatched 任务回 queued，实际 {_r[0]}"
    from src.domains.runtime.engine.health import parse_dt as _pdt
    assert _pdt(_r[8]) and abs(_pdt(_r[8]) - datetime.now(timezone.utc).timestamp()) < 60, (
        f"reap 回炉必须刷新专用计时基线 serial_wait_since，实际 {_r[8]!r}")

    svc._check_stale_queued_tasks()
    assert _row("t_i3635_reap")[0] == "queued", (
        "reap 回炉后旧任务应重新获得完整 900s，不得被陈旧 created_at 立即误判死")


def test_claim_running_clears_queued_baseline(monkeypatch):
    """claim→running 必须清空 serial_wait_since，避免旧基线下轮复活。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36373, tag="coding")
    _mk_task("t_i3635_clr", "queued", ago=5000, pool=[36373], tag="coding",
             isid=SID + "-clear", runtime_id=36373, seq=EVT_BASE + 22,
             serial_wait_since=_iso(5000))

    got = svc.claim(36373)
    assert got and got["id"] == "t_i3635_clr", f"应能认领，实际 {got!r}"
    _r = _row("t_i3635_clr")
    assert _r[0] == "running"
    assert _r[8] is None, f"claim→running 必须清空 serial_wait_since，实际 {_r[8]!r}"


def test_selector_track_has_hard_window_safety_net(monkeypatch):
    """selector 轨可达但无人认领，超过 900s 也必须判死（不能永久 continue）。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.engine_select as es

    monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
    monkeypatch.setattr(svc, "_check_pool_selector_reachable", lambda *a, **kw: True)
    monkeypatch.setattr(svc, "_SERVER_CLAIM_COMPENSATION_ENABLED", False, raising=False)

    # Issue #5360：分类尺子依赖真实候选引擎，空闲引擎存在才判为 unclaimed（可宽限）。
    _mk_engine(36356, tag="coding")

    _mk_task("t_i3635_sel", "queued",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, pool=None, isid=SID + "-sel")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET pool_selector=? WHERE id='t_i3635_sel'",
            (json.dumps({"tags": ["coding"]}),))
        db.commit()

    # Issue #5360：selector 轨可达（存在空闲引擎）→ 先给一次宽限，宽限用尽才判死。
    svc._check_stale_queued_tasks()
    status, _rt, errors, *_ = _row("t_i3635_sel")
    assert status == "queued", f"selector 可达时硬窗口命中应先给一次宽限，实际 {status}"
    assert svc._UNCLAIMED_GRACE_MARKER in (errors or ""), (
        f"授予宽限必须留下持久化标记，实际 errors={errors!r}")

    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    svc._check_stale_queued_tasks()
    status, _rt, errors, *_ = _row("t_i3635_sel")
    assert status == "failed", f"宽限用尽 selector 仍无人认领应判死，实际 {status}"
    assert "SELECTOR_UNCLAIMED" in (errors or ""), (
        f"硬窗口安全网文案缺失，实际 errors={errors!r}")
    assert "Issue #5360" in (errors or ""), (
        f"判死原因必须说明已复查/宽限，实际 errors={errors!r}")


# ===== 4. 600s 无会话自动重派一次（限 1 次，审计留痕） =====

def _seed_no_session(tid, seq, *, ago=700, errors="", attempts=0, isid=SID + "-ns",
                     pool=None, redispatch_count=0):
    # busy=1：模拟该引擎已认领任务（占 1 槽），重派归还后应归零——否则「归还槽位」是空断言
    _mk_engine(36355, tag="coding", busy=1)
    _mk_task(tid, "pending_self_report", seq=seq, ago=ago, pool=pool, tag="coding",
             isid=isid, runtime_id=36355, pending_since=_iso(ago), errors=errors,
             attempts=attempts, redispatch_count=redispatch_count)


def test_no_session_redispatched_once_then_terminal():
    from src.domains.runtime.engine.scheduler import (
        NO_SESSION_REDISPATCH_CODE, _sweep_pending_self_report_timeouts,
    )

    _seed_no_session("t_i3635_ns1", EVT_BASE + 10)
    n = _sweep_pending_self_report_timeouts()

    status, _rt, errors, attempts, started_at, pending_since, runtime_id, rcount, *_ = _row(
        "t_i3635_ns1")
    assert n == 0, "首次无会话是重派而非判死"
    assert status == "queued", f"600s 无会话应自动重派一次，实际 {status}"
    assert int(attempts) == 0, "重派不得复用/污染通用 attempts（须走专用计数）"
    assert int(rcount) == 1, "重派必须递增 no_session_redispatch_count 专用计数"
    assert started_at is None and pending_since is None
    assert runtime_id == 0, "重派必须归零定向引擎以便其它引擎认领"
    entries = json.loads(errors or "[]")
    assert any(isinstance(e, dict) and e.get("error_code") == NO_SESSION_REDISPATCH_CODE
               and e.get("redispatch_attempt") == 1 for e in entries), (
        f"必须留重派审计（redispatch_attempt=1），实际 errors={errors}")
    assert _event(EVT_BASE + 10)[0] == "pending", "重派后事件应回到 pending"
    with db_lock:
        busy = db.cursor().execute(
            "SELECT busy_slots FROM agent_runtimes WHERE id=36355").fetchone()[0]
    assert busy == 0, "重派必须归还 busy slot"

    # 模拟再次被认领后仍无会话：已带重派标记 → 第二次直接终态
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='pending_self_report', pending_since=?, "
                  "started_at=?, runtime_id=36355 WHERE id='t_i3635_ns1'",
                  (_iso(700), _iso(0)))
        c.execute("UPDATE events SET status='running' WHERE seq=?", (EVT_BASE + 10,))
        db.commit()

    n2 = _sweep_pending_self_report_timeouts()
    status2, _rt2, errors2, *_ = _row("t_i3635_ns1")
    assert n2 >= 1
    assert status2 == "timeout_failed", f"重派一次仍无会话应终态，实际 {status2}"
    assert "自动重派" in (errors2 or ""), f"终态文案应交代已重派过，实际: {errors2}"
    assert _event(EVT_BASE + 10)[0] == "failed"


def test_no_session_redispatch_limited_to_one():
    """已带重派标记的任务不会再次重派（限 1 次），直接终态。"""
    from src.domains.runtime.engine.scheduler import (
        NO_SESSION_REDISPATCH_CODE, _sweep_pending_self_report_timeouts,
    )

    marker = json.dumps([{"error_code": NO_SESSION_REDISPATCH_CODE,
                          "redispatch_attempt": 1, "reason": "PENDING_NO_SESSION_TIMEOUT"}])
    _seed_no_session("t_i3635_ns2", EVT_BASE + 11, errors=marker)

    _sweep_pending_self_report_timeouts()
    status, _rt, errors, *_ = _row("t_i3635_ns2")
    assert status == "timeout_failed", f"已重派过的任务不得再重派，实际 {status}"


def test_no_session_redispatch_ignores_unrelated_attempts():
    """通用 attempts 被无关回收路径自增，不得抑制 AC3 的自动重派。"""
    from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts

    # dispatched/running 回收与 _do_requeue 会把 attempts 抬到 >= MAX，但无 NO_SESSION 标记
    _seed_no_session("t_i3635_ns3", EVT_BASE + 12, errors="[]", attempts=5)

    _sweep_pending_self_report_timeouts()
    status, _rt, _errors, attempts, _sa, _ps, _rid, rcount, *_ = _row("t_i3635_ns3")
    assert status == "queued", (
        f"无关 attempts=5 不得抑制无会话重派，实际 {status}")
    assert int(rcount) == 1, "必须走专用计数完成重派"
    assert int(attempts) == 5, "重派不得改动通用 attempts"


def test_no_session_redispatch_dedicated_count_blocks_second():
    """专用计数已达到上限（即使 errors 标记被挤出窗口）仍阻止二次重派。"""
    from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts

    _seed_no_session("t_i3635_ns4", EVT_BASE + 13, errors="[]", attempts=0,
                     redispatch_count=1)

    _sweep_pending_self_report_timeouts()
    status, _rt, _errors, attempts, _sa, _ps, _rid, rcount, *_ = _row("t_i3635_ns4")
    assert status == "timeout_failed", (
        f"专用计数=1 时不得二次重派，实际 {status}")
    assert int(rcount) == 1, "专用计数不得再次递增"


def test_redispatch_clears_pool_and_other_engine_claims(monkeypatch):
    """重派清空 pool_engine_ids 后，另一健康引擎可真实认领（AC3 闭环）。"""
    from src.domains.runtime.engine.scheduler import _sweep_pending_self_report_timeouts
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    # 原池绑定到故障引擎 36355；重派后应降级广播
    _mk_engine(36355, tag="coding", busy=1)
    _mk_engine(36356, tag="coding")
    _mk_task("t_i3635_pool", "pending_self_report", seq=EVT_BASE + 14, ago=700,
             pool=[36355], tag="coding", isid=SID + "-pool", runtime_id=36355,
             pending_since=_iso(700))

    n = _sweep_pending_self_report_timeouts()
    assert n == 0
    _r = _row("t_i3635_pool")
    assert _r[0] == "queued", f"应重派回 queued，实际 {_r[0]}"
    assert (_r[9] or "") == "", f"重派必须清空 pool_engine_ids，实际 {_r[9]!r}"
    assert (_r[10] or "") == "degraded", f"重派应标记 degraded 广播，实际 {_r[10]!r}"

    got = svc.claim_by_tag("coding", 36356)
    assert got and got["id"] == "t_i3635_pool", (
        f"重派后另一健康引擎必须能认领，实际 {got!r}")
    # AC3 链路：认领即进入执行通道（running + 绑定新引擎 + started_at）。
    # 会话建立/执行发生在 worker 侧（ACP session/new），非服务端单测边界。
    _after = _row("t_i3635_pool")
    assert _after[0] == "running", f"认领后应转 running 进入执行通道，实际 {_after[0]}"
    assert _after[6] == 36356, f"认领后 runtime_id 应绑定新引擎，实际 {_after[6]}"
    assert _after[4], "认领后必须写 started_at（执行通道已开始）"


def test_batch_recover_stale_task_gets_full_hard_window(monkeypatch):
    """batch_recover_stale_tasks 回收 dispatched → 同样刷新基线并重算 900s（补齐路径覆盖）。"""
    from src.domains.runtime.engine import service as svc
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)

    _mk_engine(36362, tag="coding")
    tid = "t_i3635_batch_old"
    _mk_task(tid, "dispatched", ago=7200, pool=[36362], tag="coding",
             isid=SID + "-bt", seq=EVT_BASE + 7)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET started_at=? WHERE id=?", (_iso(400), tid))
        db.commit()

    res = svc.batch_recover_stale_tasks(timeout_seconds=300)
    assert res["recovered"] == 1, f"应回收 1 条 stale dispatched，实际 {res}"
    _r = _row(tid)
    assert _r[0] == "queued"
    from src.domains.runtime.engine.health import parse_dt as _pdt
    assert _pdt(_r[8]) and abs(_pdt(_r[8]) - datetime.now(timezone.utc).timestamp()) < 60, (
        f"批量回收也必须刷新专用计时基线 serial_wait_since，实际 {_r[8]!r}")

    svc._check_stale_queued_tasks()
    assert _row(tid)[0] == "queued", "回收回炉的任务同样获得完整 900s 硬窗口"


def test_manual_redispatch_refreshes_queued_baseline_source_guard():
    """Issue #3635：events.py 手工重派回队必须刷新 serial_wait_since 基线。

    该路径仅在 plugin mode 下执行且依赖大量路由上下文，行为级覆盖成本高；
    用源级守卫锁定 helper 调用，避免回队路径漏刷新后被陈旧 created_at 立即误判死。
    """
    from src.domains.runtime.pipeline import redispatch_flow

    src = "".join(inspect.getsource(f) for f in (
        redispatch_flow.REDISPATCH_EVENT_STAGE_FUNCS
        + redispatch_flow.REDISPATCH_EVENT_STAGE_HELPERS))
    assert "_queued_baseline_set_fragment()" in src, (
        "events._redispatch_event 回队必须调用 _queued_baseline_set_fragment() 刷新基线")
