"""追踪回填移出请求路径的回归测试。

覆盖：请求侧只读、批量硬上限、读/算/写锁段分离、指标暴露、后台循环注册与告警规则。
"""
import inspect
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import trace as tr  # noqa: E402

UID = 7331
REPO = "gitcode:org/trace-mine"
PREFIX = "t_trc9"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_trc%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _insert_unstamped(tid, repo_key=REPO, issue_id="#7"):
    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, agent_type,"
            " user_id, status, issue_id, event_seq, created_at, started_at, completed_at, errors,"
            " trace_id, pipeline_trace_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "s-" + tid, 262, "p", repo_key, "coding", UID, "completed", issue_id, 1,
             now, now, now, "", "", ""))
        db.commit()


def _drain_legacy():
    """把库里既有未回填行排空，避免干扰批量上限断言。"""
    for _ in range(50):
        if tr.stamp_missing(limit=200) == 0:
            return
    raise AssertionError("legacy unstamped rows did not drain")


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def test_pipeline_query_does_not_stamp_on_request():
    """GET 路径（timeline/pipeline_by_issue）只读，不再顺手回填 trace_id。"""
    _grant(REPO)
    ptrace = tr.pipeline_trace_id(REPO, "#7", PREFIX + "000")
    _insert_unstamped(PREFIX + "000")
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET trace_id='', pipeline_trace_id=? WHERE id=?",
                  (ptrace, PREFIX + "000"))
        db.commit()

    user = {"id": UID, "username": "u", "org_id": 0}
    d = tr.pipeline_by_issue(user, "org/trace-mine", "#7")
    assert d["tasks"], "按流水线 id 仍应能查到未回填任务"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT trace_id, pipeline_trace_id FROM agent_tasks WHERE id=?",
                  (PREFIX + "000",))
        trace_id, pipeline_id = c.fetchone()
    assert trace_id == "", "请求路径不得回填 trace_id"
    assert pipeline_id == ptrace


def test_stamp_missing_batch_is_capped_at_200():
    _drain_legacy()
    for i in range(205):
        _insert_unstamped(f"{PREFIX}{i:03d}")
    n = tr.stamp_missing(limit=5000, trigger="manual")
    assert n == 200, f"单批必须钳到 200 行，实际 {n}"
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM agent_tasks WHERE id LIKE ? AND trace_id != ''",
                  (PREFIX + "%",))
        stamped = int(c.fetchone()[0])
    assert stamped == 200, stamped


def test_ids_computed_outside_lock_and_read_write_use_separate_sections(monkeypatch):
    """读与写各占一段锁，id 计算在锁外（避免请求/后台线程长持全局 db_lock）。"""
    import src.domains.runtime.public as rp
    import src.kernel.owner_db as owner_db
    import src.kernel.domain_read as domain_read

    state = {"depth": 0, "enters": 0, "id_depth": [], "read_depth": [], "write_depth": []}

    class FakeLock:
        def __enter__(self):
            state["depth"] += 1
            state["enters"] += 1
            return self

        def __exit__(self, *a):
            state["depth"] -= 1
            return False

    monkeypatch.setattr(owner_db, "owner_lock", lambda domain: FakeLock())
    monkeypatch.setattr(domain_read, "runtime_lib", lambda *a, **k: None)

    def _fake_read(limit):
        state["read_depth"].append(state["depth"])
        assert limit == 200, limit
        return [("t_fake1", "rk", "#1")]

    def _fake_write(pairs):
        state["write_depth"].append(state["depth"])
        return len(pairs)

    monkeypatch.setattr(rp, "trace_unstamped_tasks", _fake_read)
    monkeypatch.setattr(rp, "stamp_task_traces_any", _fake_write)

    real_task_id = tr.task_trace_id

    def _spy_task_id(tid):
        state["id_depth"].append(state["depth"])
        return real_task_id(tid)

    monkeypatch.setattr(tr, "task_trace_id", _spy_task_id)
    n = tr.stamp_missing(limit=9999, trigger="background")
    assert n == 1
    assert state["enters"] == 2, "读与写必须是两段独立临界区"
    assert state["read_depth"] == [1] and state["write_depth"] == [1]
    assert state["id_depth"] and all(d == 0 for d in state["id_depth"]), \
        f"id 必须在锁外计算，实际深度 {state['id_depth']}"


def test_metrics_exposed_after_stamp(monkeypatch):
    import src.domains.runtime.public as rp
    import src.kernel.domain_read as domain_read
    import src.kernel.owner_db as owner_db
    from prometheus_client import generate_latest

    class FakeLock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(owner_db, "owner_lock", lambda domain: FakeLock())
    monkeypatch.setattr(domain_read, "runtime_lib", lambda *a, **k: None)
    monkeypatch.setattr(rp, "trace_unstamped_tasks", lambda limit: [("t_fake2", "rk", "#2")])
    monkeypatch.setattr(rp, "stamp_task_traces_any", lambda pairs: len(pairs))
    assert tr.stamp_missing(trigger="manual", op="manual_stamp") == 1

    from src.domains.insight.observability import registry
    text = generate_latest(registry).decode("utf-8", "ignore")
    assert "grape_obs_trace_lock_hold_seconds" in text
    assert "grape_obs_trace_lock_hold_seconds_count{op=\"manual_stamp\"}" in text
    assert "grape_obs_trace_stamp_rows_total" in text
    assert 'grape_obs_trace_stamp_rows_total{outcome="ok",trigger="manual"}' in text


def test_background_stamp_failure_propagates_to_loop(monkeypatch):
    """后台循环必须看到回填失败（否则 loops.fail 不触发、告警静默）。"""
    import src.domains.runtime.public as rp
    import src.kernel.domain_read as domain_read
    import src.kernel.owner_db as owner_db

    class FakeLock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(owner_db, "owner_lock", lambda domain: FakeLock())
    monkeypatch.setattr(domain_read, "runtime_lib", lambda *a, **k: None)
    monkeypatch.setattr(rp, "trace_unstamped_tasks", lambda limit: [("t_fail1", "rk", "#1")])

    def _boom(pairs):
        raise RuntimeError("stamp write failed")

    monkeypatch.setattr(rp, "stamp_task_traces_any", _boom)

    with pytest.raises(RuntimeError):
        tr.stamp_missing(trigger="background", raise_on_error=True)
    assert tr.stamp_missing(trigger="manual") == 0, "请求/启动路径须保持吞异常、返回 0"


def test_background_loop_registered_and_cancelled():
    from src.domains.insight.observability import loops
    from src.api import server_tasks as st

    assert "obs_trace_stamp" in loops.KNOWN
    start_src = inspect.getsource(st.start_insight_tasks)
    assert "obs_trace_stamp" in start_src
    assert 'background_owner("obs_trace_stamp")' in start_src
    assert 'trigger="startup"' in start_src
    assert 'trigger="background"' in start_src
    assert "raise_on_error=True" in start_src, "后台循环须把失败暴露给 loops.fail"
    stop_src = inspect.getsource(st.stop_insight_tasks)
    assert "obs_trace_stamp_task" in stop_src


def test_alerts_reference_new_metric_and_loop():
    yaml = pytest.importorskip("yaml")
    path = os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "alerts.yml")
    data = yaml.safe_load(open(path, encoding="utf-8"))
    rules = {r.get("alert"): r for g in data.get("groups", []) for r in g.get("rules", [])}
    hold = rules.get("GrapeObsTraceLockHoldHigh")
    loop = rules.get("GrapeObsTraceStampLoopFailing")
    assert hold is not None, "缺少 GrapeObsTraceLockHoldHigh"
    assert "grape_obs_trace_lock_hold_seconds_bucket" in hold["expr"]
    assert hold.get("for") == "5m"
    assert loop is not None, "缺少 GrapeObsTraceStampLoopFailing"
    assert "grape_obs_loop_failures_total" in loop["expr"]
    assert 'loop="obs_trace_stamp"' in loop["expr"]
    assert loop.get("for") == "5m"
