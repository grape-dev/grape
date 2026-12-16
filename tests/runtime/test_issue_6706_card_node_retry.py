"""Issue #6706: PR 订阅卡片节点重派的有界重试（连续失败计数 + 指数退避 + 上限熔断）。

覆盖验收（docs/issue-6706/spec.md）：
- 同卡片同节点同因连败累计（异因即断链、成功终态即复位）；
- 退避序列随失败次数递增并封顶，退避窗口内不放行、过了窗口放行；
- 连败达上限即熔断，上限可配置，`<=0` 时可整体关闭；
- 被策略拦下的派发行不计入连败（自回吐防护）；
- 派发漏斗集成：熔断/退避时**不建任务**，事件收口带熔断/退避诊断与可读回执。

纯逻辑部分直接断言 `card_node_retry` 结论；集成部分走 `_enqueue_pipeline_task`（所有
派发路径的唯一漏斗），只覆盖被拦下的分支——放行分支会走到引擎选择，不在本文件铺开。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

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


# ------------------------------------------------------------------ 纯逻辑


def _row(seq, status, code="", at="", event_type="a2a_event"):
    return {"seq": seq, "status": status, "event_type": event_type,
            "failure_info": json.dumps({"error_code": code} if code else {}),
            "completed_at": at}


def test_account_counts_same_cause_chain():
    acc = CNR.account_from_rows([
        _row(2, "failed", "EXEC_FAILED"), _row(1, "failed", "EXEC_FAILED")])
    assert acc["consecutive"] == 2
    assert acc["last_error_code"] == "EXEC_FAILED"
    assert acc["last_failed_seq"] == 2


def test_account_resets_on_success():
    acc = CNR.account_from_rows([
        _row(3, "completed"), _row(2, "failed", "EXEC_FAILED"),
        _row(1, "failed", "EXEC_FAILED")])
    assert acc["consecutive"] == 0
    assert acc["last_error_code"] == ""


def test_account_breaks_chain_on_different_cause():
    acc = CNR.account_from_rows([
        _row(3, "failed", "BINDING_STALE"), _row(2, "failed", "EXEC_FAILED"),
        _row(1, "failed", "EXEC_FAILED")])
    assert acc["consecutive"] == 1
    assert acc["last_error_code"] == "BINDING_STALE"


def test_account_skips_gate_rows_without_breaking_chain():
    """被策略自己拦下的派发行既不计入，也不打断连败链（自回吐防护）。"""
    acc = CNR.account_from_rows([
        _row(3, "failed", CNR.GATE_ERROR_CODE_BACKOFF),
        _row(2, "failed", "EXEC_FAILED"),
        _row(1, "failed", "EXEC_FAILED")])
    assert acc["consecutive"] == 2
    assert acc["last_error_code"] == "EXEC_FAILED"


def test_account_ignores_receipt_rows():
    """失败回执/审计行写在同一维度且是 completed 终态，但不得把连败链判成复位。"""
    acc = CNR.account_from_rows([
        _row(4, "completed", event_type="runtime_blocked"),
        _row(3, "failed", "EXEC_FAILED"),
        _row(2, "completed", event_type="runtime_blocked"),
        _row(1, "failed", "EXEC_FAILED")])
    assert acc["consecutive"] == 2
    assert acc["last_error_code"] == "EXEC_FAILED"


def test_backoff_sequence_increases_and_caps():
    delays = [FA.compute_backoff_seconds(n) for n in range(1, 8)]
    assert delays == [60, 120, 240, 480, 960, 1800, 1800]
    assert FA.compute_backoff_seconds(0) == 0


def test_evaluate_allows_first_dispatch_regardless_of_anything():
    decision = CNR.evaluate({"consecutive": 0}, now=NOW)
    assert decision["allow"] is True and decision["reason"] == "ok"


def test_evaluate_defers_within_backoff_window():
    acc = {"consecutive": 2, "last_error_code": "EXEC_FAILED",
           "last_failed_at": (NOW - timedelta(seconds=30)).isoformat()}
    decision = CNR.evaluate(acc, now=NOW)
    assert decision["allow"] is False
    assert decision["reason"] == "backoff"
    assert decision["circuit"] is False
    assert decision["backoff_seconds"] == 120
    assert decision["retry_after_seconds"] == 90


def test_evaluate_allows_after_backoff_window():
    acc = {"consecutive": 2, "last_error_code": "EXEC_FAILED",
           "last_failed_at": (NOW - timedelta(seconds=121)).isoformat()}
    decision = CNR.evaluate(acc, now=NOW)
    assert decision["allow"] is True


def test_evaluate_circuit_at_default_limit():
    acc = {"consecutive": 3, "last_error_code": "EXEC_FAILED",
           "last_failed_at": NOW.isoformat()}
    decision = CNR.evaluate(acc, now=NOW)
    assert decision["circuit"] is True
    assert decision["allow"] is False
    assert decision["limit"] == 3


def test_evaluate_limit_is_configurable():
    acc = {"consecutive": 3, "last_error_code": "EXEC_FAILED",
           "last_failed_at": (NOW - timedelta(hours=1)).isoformat()}
    assert CNR.evaluate(acc, now=NOW, limit=5)["circuit"] is False
    assert CNR.evaluate({**acc, "consecutive": 5}, now=NOW, limit=5)["circuit"] is True


def test_evaluate_limit_zero_disables_gate():
    acc = {"consecutive": 9, "last_error_code": "EXEC_FAILED",
           "last_failed_at": NOW.isoformat()}
    decision = CNR.evaluate(acc, now=NOW, limit=0)
    assert decision["allow"] is True and decision["reason"] == "disabled"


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
        try:
            c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
        db.commit()


def _seed(seq_status, code="", age_seconds=0):
    """播种一条同卡片同节点的终态事件；返回 seq。"""
    from src.domains.runtime.event_store import append_event
    _at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    seq = append_event(repo_key=REPO_KEY, event_type="a2a_event", title="t",
                       issue_id=CARD_ID, agent_type=NODE, source="a2a",
                       status=seq_status, result="seeded", completed_at=_at)
    assert seq > 0
    if code:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET failure_info=? WHERE seq=?",
                      (json.dumps({"error_code": code}), seq))
            db.commit()
    return seq


def _pending_card_event():
    from src.domains.runtime.event_store import append_event
    return append_event(repo_key=REPO_KEY, event_type="a2a_event", title="card dispatch",
                        issue_id=CARD_ID, agent_type=NODE, source="a2a", status="pending")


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


def _dispatch(seq):
    """走唯一派发漏斗（被拦下时不会走到引擎选择/建任务）。"""
    return EP._enqueue_pipeline_task(
        REPO_KEY, seq, NODE, "opencode", "qa-skill",
        {"issue_id": CARD_ID, "_pr_sub_scene_id": "scene6706"},
        0, "", 1, CARD_ID)


# ------------------------------------------------------------------ 漏斗集成


def test_circuit_blocks_dispatch_and_records_reason():
    _clean()
    for _i, _age in enumerate((600, 360, 120)):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert _dispatch(seq) == ""
    row = _event_row(seq)
    assert row is not None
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


def test_success_resets_so_dispatch_passes():
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=600)
    _seed("failed", "EXEC_FAILED", age_seconds=300)
    _seed("completed", age_seconds=10)
    seq = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq, NODE, CARD_ID,
                                    {"issue_id": CARD_ID}) is False
    assert (_event_row(seq)[0] or "") == "pending"


def test_gate_row_does_not_grow_the_chain():
    """被拦下的派发行不计入连败：连拦两次也不得把卡片推进熔断。"""
    _clean()
    _seed("failed", "EXEC_FAILED", age_seconds=5)
    for _i in range(2):
        seq = _pending_card_event()
        assert _dispatch(seq) == ""
        row = _event_row(seq)
        assert json.loads(row[2] or "{}").get("error_code") == CNR.GATE_ERROR_CODE_BACKOFF
    acc = CNR.account_from_rows(EP._card_node_failure_rows(REPO_KEY, CARD_ID, NODE, 10 ** 9))
    assert acc["consecutive"] == 1
    assert acc["last_error_code"] == "EXEC_FAILED"
    assert CNR.evaluate(acc)["circuit"] is False


def test_limit_is_configurable_through_env(monkeypatch):
    _clean()
    for _i, _age in enumerate((600, 300)):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq, NODE, CARD_ID,
                                    {"issue_id": CARD_ID}) is False
    monkeypatch.setenv("GRAPE_CARD_NODE_RETRY_LIMIT", "2")
    seq2 = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq2, NODE, CARD_ID,
                                    {"issue_id": CARD_ID}) is True


def test_gate_disabled_by_zero_limit(monkeypatch):
    _clean()
    for _i, _age in enumerate((600, 300, 120)):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    monkeypatch.setenv("GRAPE_CARD_NODE_RETRY_LIMIT", "0")
    seq = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq, NODE, CARD_ID,
                                    {"issue_id": CARD_ID}) is False
    assert (_event_row(seq)[0] or "") == "pending"


def test_human_redispatch_bypasses_circuit():
    """熔断后必须留人工重开的路：重派入口以 bypass 调漏斗，不被本策略拦下。"""
    _clean()
    for _i, _age in enumerate((600, 360, 120)):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq, NODE, CARD_ID,
                                    {"issue_id": CARD_ID}) is True
    seq2 = _pending_card_event()
    EP._enqueue_pipeline_task(
        REPO_KEY, seq2, NODE, "opencode", "qa-skill",
        {"issue_id": CARD_ID, "_pr_sub_scene_id": "scene6706"},
        0, "", 1, CARD_ID, card_retry_bypass=True)
    info = json.loads((_event_row(seq2)[2] or "{}"))
    assert info.get("error_code") not in CNR.GATE_ERROR_CODES


def test_non_pr_subscription_dispatch_is_not_gated():
    """非 PR 订阅卡片（普通 Issue 节点）不叠加本策略，保持既有派发语义。"""
    _clean()
    for _i, _age in enumerate((600, 300, 120)):
        _seed("failed", "EXEC_FAILED", age_seconds=_age)
    seq = _pending_card_event()
    assert EP._card_node_retry_gate(REPO_KEY, seq, NODE, "#6706", {}) is False
    assert (_event_row(seq)[0] or "") == "pending"