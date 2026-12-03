"""Issue #5484：完成时点缺交接 → 通用场景自动补派（compensated_by=auto）。

Seam（一次一块，行为断言，不测内部实现细节）：

1. ``handoff_autocompensate.auto_compensate_missing_handoff(task, report,
   dispatcher=..., identity=...)``——补派核心。``dispatcher`` 是注入的派发适配器
   （生产实现走既有 a2a 端点），测试用 fake 记录请求并落一条 ``a2a_event`` 模拟下游创建；
2. 同函数二次调用 = 幂等（复用规范交棒键 + errors 认领标记）；
3. 开关 meta ``handoff:auto_compensate`` 关闭 → 只告警不补派（status=disabled、零派发）；
4. 派发失败不改任务终态、不抛错（剩余由巡检补偿兜底）。

判定输入直接复用既有 ``handoff_guard.check_task_handoff`` 的报告，保证「缺交接」
与其他路径同口径。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_autocompensate as hac
from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.event_store import append_event

REPO = "gitcode:ac/repo"
ISSUE_NUM = 8801
TASK = "t_autocomp_8801"
IDENTITY = {"id": "9", "auth_type": "jwt", "username": "host-user-9"}

NODES = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-ac-5484'")
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO, f"#{ISSUE_NUM}"))
        c.execute("DELETE FROM meta WHERE key='handoff:auto_compensate'")
        db.commit()


def setup_function(_fn):
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed(nodes=NODES, issue_status="processing"):
    """场景 + issue + 任务行（补派要读/写 agent_tasks.errors，任务行必须存在）。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES ('scene-ac-5484', 'ac', ?, 1, ?)",
            (json.dumps(nodes, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', ?, 'scene-ac-5484')",
            (REPO, str(ISSUE_NUM), issue_status),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at) "
            "VALUES (?, 'sess', 1, ?, 'coding', 'p', 'running', ?, 0, "
            "'2026-11-30T00:00:00+00:00')",
            (TASK, REPO, f"#{ISSUE_NUM}"),
        )
        db.commit()


def _task():
    return {
        "id": TASK,
        "repo_key": REPO,
        "agent_type": "coding",
        "issue_id": f"#{ISSUE_NUM}",
        "event_seq": 0,
        "started_at": "2026-11-30T00:00:00+00:00",
        "created_at": "2026-11-30T00:00:00+00:00",
    }


def _missing_report():
    rep = hg.check_task_handoff(_task())
    assert rep["status"] == hg.STATUS_MISSING
    return rep


class _Dispatcher:
    """派发适配器替身：记录请求 + 落一条 a2a_event（模拟下游任务创建）。"""

    def __init__(self, ok=True, raise_exc=None):
        self.calls = []
        self.ok = ok
        self.raise_exc = raise_exc

    def __call__(self, request):
        self.calls.append(request)
        if self.raise_exc:
            raise self.raise_exc
        if not self.ok:
            return {"ok": False, "error": "skipped_by_guard"}
        seq = append_event(
            repo_key=REPO, event_type="a2a_event", agent_type=request["agent"],
            payload={"issue_number": ISSUE_NUM,
                     "context": request["payload"].get("context", "")},
            status="queued",
        )
        return {"ok": True, "seq": seq}


def _call(dispatcher, identity=IDENTITY):
    return hac.auto_compensate_missing_handoff(
        _task(), _missing_report(), dispatcher=dispatcher, identity=identity)


# ----------------------------------------------------------- S1 补派核心


def test_missing_handoff_dispatches_once_with_auto_marker():
    """缺交接 → 派发一次，载荷带 compensated_by=auto + 规范幂等键，context 含标记。"""
    _seed()
    fake = _Dispatcher()
    out = _call(fake)

    assert out["status"] == "compensated"
    assert len(fake.calls) == 1
    req = fake.calls[0]
    assert req["agent"] == "qa", "目标棒 = 场景节点 next"
    payload = req["payload"]
    assert payload["compensated_by"].startswith("auto")
    assert payload["compensated_by"] in payload["context"], (
        "a2a 端点只把 context 落进事件——标记必须同时进 context 才可审计")
    assert req["idempotency_key"] == f"handoff:{TASK}:qa"
    assert req["user"] == IDENTITY


def test_compensated_event_is_visible_on_issue_stream():
    """补派后事件流出现带 compensated_by=auto 的 a2a_event（审计可见）。"""
    _seed()
    _call(_Dispatcher())
    with db_lock:
        rows = db.cursor().execute(
            "SELECT payload FROM events WHERE repo_key=? AND issue_id=? "
            "AND event_type='a2a_event'", (REPO, f"#{ISSUE_NUM}")).fetchall()
    assert rows, "补派必须落一条 a2a_event"
    blob = " ".join(str(r[0]) for r in rows)
    assert "compensated_by=auto" in blob


def test_switch_off_only_alerts_without_dispatch():
    """开关关闭 → status=disabled，零派发（回退只告警）。"""
    _seed()
    with db_lock:
        db.cursor().execute("INSERT INTO meta (key, value) VALUES ('handoff:auto_compensate', '0')")
        db.commit()
    fake = _Dispatcher()
    out = _call(fake)
    assert out["status"] == "disabled"
    assert out["reason"] == "switch_off"
    assert fake.calls == []


def test_not_missing_or_no_target_is_not_applicable():
    """判定不是 missing / 无目标棒 → 不派发（fail-open，不误派）。"""
    _seed()
    fake = _Dispatcher()
    task = _task()
    rep = dict(_missing_report())
    rep["status"] = hg.STATUS_OK
    assert hac.auto_compensate_missing_handoff(
        task, rep, dispatcher=fake, identity=IDENTITY)["status"] == "not_applicable"
    rep2 = dict(_missing_report(), target_agent="")
    out2 = hac.auto_compensate_missing_handoff(
        task, rep2, dispatcher=fake, identity=IDENTITY)
    assert out2["status"] == "not_applicable"
    assert fake.calls == []


def test_no_identity_degrades_without_impersonation():
    """无托管主体 → 降级不派发（不冒用无关身份），任务终态不受影响。"""
    _seed()
    fake = _Dispatcher()
    out = hac.auto_compensate_missing_handoff(
        _task(), _missing_report(), dispatcher=fake, identity=None)
    assert out["status"] == "no_identity"
    assert fake.calls == []
    with db_lock:
        st = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    assert st[0] == "running", "补派链路不得改任务终态"


# ----------------------------------------------------------- S2 幂等


def test_second_call_is_idempotent():
    """同一任务二次补派 → 只派发一次（认领标记生效），幂等键同一条。

    第二次沿用第一次的判定报告：真实竞态是两条收尾路径（端点二次命中 / 流结束）
    在补派事件落库前各自拿到同一份 missing 报告，认领标记必须挡住第二发。
    """
    _seed()
    fake = _Dispatcher()
    rep = _missing_report()
    first = hac.auto_compensate_missing_handoff(
        _task(), rep, dispatcher=fake, identity=IDENTITY)
    second = hac.auto_compensate_missing_handoff(
        _task(), rep, dispatcher=fake, identity=IDENTITY)
    assert first["status"] == "compensated"
    assert second["status"] == "skipped"
    assert second["reason"] == "already_compensated"
    assert len(fake.calls) == 1
    assert second["idempotency_key"] == first["idempotency_key"]


def test_failed_dispatch_can_retry_and_keeps_task_alive():
    """派发失败：不抛错、任务不改终态；允许下一次补派重试。"""
    _seed()
    boom = _Dispatcher(raise_exc=RuntimeError("a2a down"))
    out = _call(boom)
    assert out["status"] == "failed"
    assert "a2a down" in out["detail"]

    ok = _Dispatcher()
    again = _call(ok)
    assert again["status"] == "compensated"
    assert len(ok.calls) == 1

def test_duplicate_handoff_skip_is_classified_idempotent():
    """端点回 duplicate_handoff（交棒已发生）→ 记 idempotent 而不是 failed。"""
    _seed()
    calls: list = []

    def fake(request):
        calls.append(request)
        return {"ok": False, "skipped": "duplicate_handoff",
                "reason": "same issue has an active dispatch"}

    out = _call(fake)
    assert out["status"] == "compensated"
    assert out["reason"] == "idempotent_hit"
    with db_lock:
        errors = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or ""
    assert '"idempotent": true' in errors


def test_start_auto_compensation_runs_in_background(monkeypatch):
    """接线入口：后台线程执行补派、判定不符先短路（不阻塞收尾）。"""
    import time

    seen: list = []
    monkeypatch.setattr(hac, "auto_compensate_missing_handoff",
                        lambda task, rep, **kw: seen.append(rep.get("status")))
    assert hac.start_auto_compensation(_task(), {"status": "ok"}) is False
    assert seen == []

    _seed()
    assert hac.start_auto_compensation(_task(), _missing_report()) is True
    deadline = time.time() + 5
    while not seen and time.time() < deadline:
        time.sleep(0.01)
    assert seen == ["missing"]


def test_start_auto_compensation_off_switch_still_records_disabled(monkeypatch):
    """开关关闭也发起后台记账（只落 disabled 标记，不派发）。"""
    import time

    _seed()
    with db_lock:
        db.cursor().execute("INSERT INTO meta (key, value) VALUES ('handoff:auto_compensate', '0')")
        db.commit()
    fake = _Dispatcher()
    monkeypatch.setattr(hac, "dispatch_via_a2a", fake)
    assert hac.start_auto_compensation(_task(), _missing_report()) is True
    deadline = time.time() + 5
    while time.time() < deadline:
        with db_lock:
            errors = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()[0] or ""
        if "COMPLETED_NO_HANDOFF" in errors:
            break
        time.sleep(0.01)
    assert '"status": "disabled"' in errors
    assert fake.calls == []
