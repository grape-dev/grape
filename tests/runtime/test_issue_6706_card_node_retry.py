"""Issue #6706: PR 订阅卡片节点重派的有界重试（连续失败计数 + 指数退避 + 上限熔断）。

覆盖验收（docs/issue-6706/spec.md）：
- 同卡片同节点同因连败累计（异因断链、成功终态复位）；
- 退避窗口内不放行、过了窗口放行，退避序列递增封顶；
- 连败达上限即熔断，上限可配置，`<=0` 整体关闭；
- 扫描窗口只由真实节点终止行占用（拦截行/回执行不挤占）；
- 派发漏斗：被拦下的派发不建任务、事件收口带诊断；退避未到的那次排到点重派，
  重派前校验是否已被更晚的事件取代；
- 熔断的真实卡片落 awaiting_input。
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
from src.domains.runtime.pipeline import card_node_retry as CNR  # noqa: E402
from src.domains.runtime.engine import failure_accounting as FA  # noqa: E402
from src.domains.runtime.pipeline import event_pipeline as EP  # noqa: E402

REPO_KEY = "gitcode:test/pr6706"
CARD_ID = "#pr_3642_scene6706"
NODE = "qa"
NOW = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _stub_delayed_retry(monkeypatch):
    """真实 timer 会在其它用例中途触发并重派：默认桩掉，需要断言的用例自行覆盖。"""
    monkeypatch.setattr(EP, "_schedule_card_node_backoff_retry", lambda params, delay: False)
    EP._card_node_retry_pending.clear()
    yield
    EP._card_node_retry_pending.clear()


# ------------------------------------------------------------------ 纯逻辑


def _row(seq, status, code="", at="", event_type="a2a_event"):
    return {"seq": seq, "status": status, "event_type": event_type,
            "failure_info": json.dumps({"error_code": code} if code else {}),
            "completed_at": at}


def test_backoff_sequence_increases_and_caps():
    delays = [FA.compute_backoff_seconds(n) for n in range(1, 8)]
    assert delays == [60, 120, 240, 480, 960, 1800, 1800]
    assert FA.compute_backoff_seconds(0) == 0


def test_evaluate_defers_within_backoff_window_and_allows_after():
    _within = {"consecutive": 2, "last_error_code": "EXEC_FAILED",
               "last_failed_at": (NOW - timedelta(seconds=30)).isoformat()}
    decision = CNR.evaluate(_within, now=NOW)
    assert decision["allow"] is False and decision["reason"] == "backoff"
    assert decision["backoff_seconds"] == 120
    assert decision["retry_after_seconds"] == 90
    _after = {**_within, "last_failed_at": (NOW - timedelta(seconds=121)).isoformat()}
    assert CNR.evaluate(_after, now=NOW)["allow"] is True


def test_evaluate_circuit_at_limit_and_configurable():
    _acc = {"consecutive": 3, "last_error_code": "EXEC_FAILED",
            "last_failed_at": (NOW - timedelta(hours=1)).isoformat()}
    assert CNR.evaluate(_acc, now=NOW)["circuit"] is True
    assert CNR.evaluate(_acc, now=NOW, limit=5)["circuit"] is False
    assert CNR.evaluate({**_acc, "consecutive": 5}, now=NOW, limit=5)["circuit"] is True
    assert CNR.evaluate({"consecutive": 9, "last_failed_at": NOW.isoformat()},
                        now=NOW, limit=0)["reason"] == "disabled"


def test_account_resets_on_success_and_breaks_on_different_cause():
    assert CNR.account_from_rows([_row(3, "completed"),
                                  _row(2, "failed", "EXEC_FAILED"),
                                  _row(1, "failed", "EXEC_FAILED")])["consecutive"] == 0
    _broken = CNR.account_from_rows([_row(3, "failed", "BINDING_STALE"),
                                     _row(2, "failed", "EXEC_FAILED"),
                                     _row(1, "failed", "EXEC_FAILED")])
    assert _broken["consecutive"] == 1
    assert _broken["last_error_code"] == "BINDING_STALE"


def test_scan_window_follows_limit():
    assert CNR.scan_window(3) == 4
    assert CNR.scan_window(45) == 46
    assert CNR.scan_window(0) == 2


def test_rejection_text_carries_reason_and_counts():
    _circuit = CNR.rejection_text(CARD_ID, NODE, {
        "circuit": True, "consecutive": 3, "limit": 3, "last_error_code": "EXEC_FAILED"})
    assert "熔断" in _circuit and "3" in _circuit and "EXEC_FAILED" in _circuit
    _backoff = CNR.rejection_text(CARD_ID, NODE, {
        "circuit": False, "consecutive": 1, "limit": 3,
        "retry_after_seconds": 45, "backoff_until": "2026-12-16T06:00:45+00:00"})
    assert "退避" in _backoff and "45s" in _backoff


# ------------------------------------------------------------------ 数据库夹具


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        try:
            c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
        db.commit()
    EP._card_node_retry_pending.clear()


def _seed(status, code="", age_seconds=0, card_id=CARD_ID, event_type="a2a_event"):
    """播种一条同卡片同节点的终态事件；返回 seq。"""
    from src.domains.runtime.event_store import append_event
    _at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    seq = append_event(repo_key=REPO_KEY, event_type=event_type, title="t",
                       issue_id=card_id, agent_type=NODE, source="a2a",
                       status=status, result="seeded", completed_at=_at)
    assert seq > 0
    if code:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET failure_info=? WHERE seq=?",
                      (json.dumps({"error_code": code}), seq))
            db.commit()
    return seq


def _seed_issue(number, status="failed"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                  "VALUES (?,?,?,?,?,?)", ("u", "bot", REPO_KEY, int(number), "t", status))
        db.commit()


def _issue_status(number):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO_KEY, int(number))).fetchone()
    return (row[0] or "") if row else ""


def _pending_card_event(card_id=CARD_ID):
    from src.domains.runtime.event_store import append_event
    return append_event(repo_key=REPO_KEY, event_type="a2a_event", title="card dispatch",
                        issue_id=card_id, agent_type=NODE, source="a2a", status="pending")


def _event_row(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result, failure_info FROM events WHERE seq=?", (seq,))
        return c.fetchone()


def _task_count(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM agent_tasks WHERE event_seq=?", (seq,))
        return int(c.fetchone()[0] or 0)


def _evt(card_id=CARD_ID):
    return {"issue_id": card_id, "_pr_sub_scene_id": "scene6706"}


def _dispatch(seq, card_id=CARD_ID):
    """走唯一派发漏斗（被拦下时不会走到引擎选择/建任务）。"""
    return EP._enqueue_pipeline_task(
        REPO_KEY, seq, NODE, "opencode", "qa-skill", _evt(card_id),
        0, "", 1, card_id)


def _decide(seq, card_id=CARD_ID, evt=None):
    return EP._card_node_retry_decision(REPO_KEY, seq, NODE, card_id,
                                        _evt(card_id) if evt is None else evt)


# ------------------------------------------------------------------ 漏斗集成


def test_circuit_blocks_dispatch_and_records_reason():
    _clean()
    for _age in (600, 360, 120):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert _dispatch(seq) == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    assert "熔断" in (row[1] or "")
    info = json.loads(row[2] or "{}")
    assert info.get("error_code") == CNR.GATE_ERROR_CODE_CIRCUIT
    assert "consecutive_failures=3" in (info.get("recovery") or "")
    assert "limit=3" in (info.get("recovery") or "")
    assert _task_count(seq) == 0


def test_backoff_blocks_dispatch_and_records_retry_after():
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    seq = _pending_card_event()
    assert _dispatch(seq) == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    assert "退避" in (row[1] or "")
    info = json.loads(row[2] or "{}")
    assert info.get("error_code") == CNR.GATE_ERROR_CODE_BACKOFF
    assert "consecutive_failures=1" in (info.get("recovery") or "")
    assert "retry_after_seconds=" in (info.get("recovery") or "")
    assert _task_count(seq) == 0


def test_scan_window_keeps_real_failures_despite_gate_rows():
    """拦截行与回执行写在同一维度但要占满窗口时，连败仍须算得出来（熔断不得自噬）。"""
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    for _i in range(45):
        _seed("failed", CNR.GATE_ERROR_CODE_BACKOFF, age_seconds=4)
    for _i in range(10):
        _seed("completed", event_type="runtime_blocked", age_seconds=3)
    acc = CNR.account_from_rows(EP._card_node_failure_rows(REPO_KEY, CARD_ID, NODE, 10 ** 9))
    assert acc["consecutive"] == 1
    assert acc["last_error_code"] == "EXEC_FAILED"
    seq = _pending_card_event()
    assert _decide(seq) is not None


def test_scan_window_covers_configured_limit(monkeypatch):
    """窗口随上限走：上限大于窗口常量时熔断仍可达。"""
    _clean()
    monkeypatch.setenv("GRAPE_CARD_NODE_RETRY_LIMIT", "45")
    for _age in range(45):
        _seed("failed", "EXEC_FAILED", age_seconds=10000 + _age * 60)
    seq = _pending_card_event()
    decision = _decide(seq)
    assert decision is not None and decision["circuit"] is True
    assert decision["consecutive"] == 45


def test_success_resets_so_dispatch_passes():
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=600)
    _seed("failed", "EXEC_FAILED", age_seconds=300)
    _seed("completed", age_seconds=10)
    seq = _pending_card_event()
    assert _decide(seq) is None
    assert (_event_row(seq)[0] or "") == "pending"


def test_gate_rows_do_not_grow_the_chain():
    """被拦下的派发行不计入连败：连拦两次也不得把卡片推进熔断。"""
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    for _i in range(2):
        seq = _pending_card_event()
        assert _dispatch(seq) == ""
        assert json.loads(_event_row(seq)[2] or "{}").get("error_code") == CNR.GATE_ERROR_CODE_BACKOFF
    acc = CNR.account_from_rows(EP._card_node_failure_rows(REPO_KEY, CARD_ID, NODE, 10 ** 9))
    assert acc["consecutive"] == 1
    assert CNR.evaluate(acc)["circuit"] is False


def test_limit_is_configurable_through_env(monkeypatch):
    _clean()
    for _age in (600, 300):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    assert _decide(_pending_card_event()) is None
    monkeypatch.setenv("GRAPE_CARD_NODE_RETRY_LIMIT", "2")
    assert _decide(_pending_card_event()) is not None


def test_gate_disabled_by_zero_limit(monkeypatch):
    _clean()
    for _age in (600, 300, 120):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    monkeypatch.setenv("GRAPE_CARD_NODE_RETRY_LIMIT", "0")
    seq = _pending_card_event()
    assert _decide(seq) is None
    assert (_event_row(seq)[0] or "") == "pending"


def test_human_redispatch_bypasses_circuit():
    """熔断后必须留人工重开的路：重派入口以 bypass 调漏斗，不被本策略拦下。"""
    _clean()
    for _age in (600, 360, 120):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    assert _decide(_pending_card_event()) is not None
    seq2 = _pending_card_event()
    EP._enqueue_pipeline_task(
        REPO_KEY, seq2, NODE, "opencode", "qa-skill", _evt(),
        0, "", 1, CARD_ID, card_retry_bypass=True)
    info = json.loads((_event_row(seq2)[2] or "{}"))
    assert info.get("error_code") not in CNR.GATE_ERROR_CODES


def test_non_pr_subscription_dispatch_is_not_gated():
    """非 PR 订阅卡片（普通 Issue 节点）不叠加本策略，保持既有派发语义。"""
    _clean()
    for _age in (600, 300, 120):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert _decide(seq, card_id="#6706", evt={}) is None
    assert (_event_row(seq)[0] or "") == "pending"


# ------------------------------------------------------------------ 到点重派


def test_backoff_rejection_schedules_retry_with_original_params(monkeypatch):
    """退避未到 → 按原始派发参数排到点重派，重派前把事件抢回 running。"""
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    captured = {}
    monkeypatch.setattr(EP, "_schedule_card_node_backoff_retry",
                        lambda params, delay: captured.update(params=params, delay=delay))
    seq = _pending_card_event()
    assert _dispatch(seq) == ""
    assert captured["params"]["seq"] == seq
    assert captured["params"]["repo_key"] == REPO_KEY
    assert captured["params"]["issue_id"] == CARD_ID
    assert captured["delay"] > 0

    calls = []
    monkeypatch.setattr(EP, "_enqueue_pipeline_task",
                        lambda *a, **kw: calls.append((a, kw)))
    assert EP._run_card_node_backoff_retry(captured["params"]) is True
    assert calls, "到点应重放同一派发"
    _args, _kwargs = calls[0]
    assert not _args
    assert _kwargs["repo_key"] == REPO_KEY and _kwargs["seq"] == seq
    assert _kwargs["agent_type"] == NODE and _kwargs["issue_id"] == CARD_ID
    assert "card_retry_bypass" not in _kwargs
    assert (_event_row(seq)[0] or "") == "running"


def test_backoff_retry_skips_when_superseded(monkeypatch):
    """已有更晚的同卡片同节点事件 → 本次到点重派已被取代，不得再派。"""
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    seq = _pending_card_event()
    assert _dispatch(seq) == ""
    _seed("completed", age_seconds=1)     # 更晚的节点事件（已收敛）
    calls = []
    monkeypatch.setattr(EP, "_enqueue_pipeline_task",
                        lambda *a, **kw: calls.append((a, kw)))
    assert EP._run_card_node_backoff_retry({
        "repo_key": REPO_KEY, "seq": seq, "issue_id": CARD_ID, "agent_type": NODE}) is False
    assert not calls
    assert (_event_row(seq)[0] or "") == "failed"


# ------------------------------------------------------------------ 真实卡片熔断


def test_circuit_real_card_lands_awaiting_input(monkeypatch):
    """真实卡片熔断 → awaiting_input（事件收口不得把需求再压回 failed）。"""
    _clean()
    monkeypatch.setattr(
        "src.domains.runtime.issues_center.maybe_notify_review_point_status",
        lambda *a, **kw: None)
    _seed_issue(6706, status="failed")
    for _age in (600, 360, 120):
        _seed("failed", "EXEC_FAILED", age_seconds=_age, card_id="6706")
    seq = _pending_card_event(card_id="6706")
    assert _dispatch(seq, card_id="6706") == ""
    assert _issue_status(6706) == "awaiting_input"
    assert _task_count(seq) == 0