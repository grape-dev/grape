"""Issue #6045：调度侧归档观测（告警 + 运行中任务留证）单测。"""
from __future__ import annotations

import src.domains.runtime.engine.repo_archive_watch as watch


def test_observe_collects_running_tasks_and_dedupes(monkeypatch):
    tasks = [
        {"task_id": "t_1", "event_seq": 101, "issue_id": "#1",
         "agent_type": "coding", "status": "running"},
        {"task_id": "t_2", "event_seq": 102, "issue_id": "#2",
         "agent_type": "coding", "status": "queued"},
    ]
    monkeypatch.setattr(watch, "_active_tasks_for_repo", lambda repo_key: list(tasks))
    audits = []
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw)))
    payload = {
        "request_id": "rid-watch-1", "reason": "archived_marker",
        "failure_layer": "git_proxy",
    }
    r1 = watch.observe_repo_archived(
        "gitcode:gcw_wUSHRzOs/tomatoo", source="git_proxy", payload=payload)
    assert r1["emitted"] is True
    assert [t["task_id"] for t in r1["affected_tasks"]] == ["t_1", "t_2"]
    assert audits and audits[0][0] == "repo_archive_observed"
    assert audits[0][1]["detail"]["request_id"] == "rid-watch-1"
    assert audits[0][1]["detail"]["affected_task_ids"] == ["t_1", "t_2"]

    # 同 repo + source + request-id 窗口内去重，不重复告警/审计。
    r2 = watch.observe_repo_archived(
        "gitcode:gcw_wUSHRzOs/tomatoo", source="git_proxy", payload=payload)
    assert r2["emitted"] is False
    assert len(audits) == 1


def test_invalid_repo_ident_ignored_no_audit_or_warning(monkeypatch):
    """Issue #7596：幽灵 ident 结构非法 → 只记一次 debug，不审计/不告警。"""
    watch._ALERT_STATE.clear()
    audits, warnings, debugs = [], [], []
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw)))
    monkeypatch.setattr(watch.log, "warning",
                        lambda *a, **k: warnings.append(a))
    monkeypatch.setattr(watch.log, "debug", lambda *a, **k: debugs.append(a))
    monkeypatch.setattr(watch, "_active_tasks_for_repo",
                        lambda repo_key: (_ for _ in ()).throw(AssertionError("probe")))
    payload = {"request_id": "rid-ghost", "reason": "project_not_found"}

    r1 = watch.observe_repo_archived("gitcode:pulls/get", source="git_repo_api",
                                     payload=payload)
    assert r1["emitted"] is False
    assert audits == [] and warnings == []
    assert len(debugs) == 1

    r2 = watch.observe_repo_archived("gitcode:pulls/get", source="git_repo_api",
                                     payload=payload)
    assert r2["emitted"] is False
    assert len(debugs) == 1
    assert audits == [] and warnings == []


def test_malformed_repo_ident_ignored(monkeypatch):
    watch._ALERT_STATE.clear()
    audits, warnings = [], []
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda event_type, **kw: audits.append(event_type))
    monkeypatch.setattr(watch.log, "warning", lambda *a, **k: warnings.append(a))
    monkeypatch.setattr(watch.log, "debug", lambda *a, **k: None)
    for bad in ("gitcode:owner", "gitcode:owner/", "gitcode:/repo"):
        r = watch.observe_repo_archived(bad, source="git_proxy",
                                       payload={"request_id": f"rid-{bad}"})
        assert r["emitted"] is False, bad
    assert audits == [] and warnings == []


def test_observe_survives_task_probe_failure(monkeypatch):
    def _boom(repo_key):
        raise RuntimeError("db down")

    monkeypatch.setattr(watch, "_active_tasks_for_repo", _boom)
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit", lambda *a, **k: None)
    r = watch.observe_repo_archived(
        "gitcode:owner/repo", source="execution_fail",
        payload={"request_id": "rid-watch-2"})
    assert r["affected_tasks"] == []
    assert r["emitted"] is True


# ── 真实 DB 路径：_active_tasks_for_repo 必须覆盖 pending 且在途全集 ──────────
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock  # noqa: E402

_DB_REPO = "gitcode:issue6045/watch"


def _wipe_tasks():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (_DB_REPO,))
        db.commit()


def _insert_task(task_id, status):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-watch", 1, 1, "#6045", _DB_REPO, "coding",
             "p", status, ts))
        db.commit()


def test_active_tasks_for_repo_real_db_includes_pending():
    _wipe_tasks()
    try:
        for tid, st in (("t_q", "queued"), ("t_p", "pending"),
                        ("t_d", "dispatched"), ("t_r", "running"),
                        ("t_f", "failed"), ("t_c", "completed")):
            _insert_task(tid, st)
        tasks = watch._active_tasks_for_repo(_DB_REPO)
        ids = sorted(t["task_id"] for t in tasks)
        assert ids == ["t_d", "t_p", "t_q", "t_r"], ids
    finally:
        _wipe_tasks()


def test_classify_write_failure_observes_archived_push(monkeypatch):
    captured = {}
    monkeypatch.setattr(watch, "observe_repo_archived",
                        lambda repo_key, **kw: captured.update(
                            {"repo_key": repo_key, **kw}))
    payload = watch.classify_write_failure(
        "gitcode:o/r",
        "remote: <CH.00905403> Push failed, this project has archived "
        "(request-id HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj)")
    assert payload["error_code"] == "repo_archived"
    assert payload["failure_layer"] == "execution_write"
    assert captured["repo_key"] == "gitcode:o/r"
    assert captured["payload"]["request_id"] == \
        "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"
    assert watch.classify_write_failure("gitcode:o/r", "permission denied") is None


def test_alert_state_cap_force_evicts_oldest_when_all_fresh(monkeypatch):
    """R2 CS-03：超限按最旧时间戳强制淘汰至 cap（窗口内全新鲜也淘汰最旧）。"""
    monkeypatch.setenv(watch._ALERT_STATE_CAP_ENV, "16")
    watch._ALERT_STATE.clear()
    monkeypatch.setattr(watch, "_active_tasks_for_repo", lambda repo_key: [])
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit", lambda *a, **k: None)
    cap = 16
    for i in range(cap + 5):
        watch.observe_repo_archived(f"gitcode:owner/r{i}", source="git_proxy",
                                    payload={"request_id": f"rid-{i}"})
    assert len(watch._ALERT_STATE) <= cap, "去重键超限必须强制淘汰至 cap"
    _k = lambda i: f"gitcode:owner/r{i}|git_proxy|rid-{i}"
    assert _k(0) not in watch._ALERT_STATE, "最旧键必须被淘汰（全新鲜不豁免）"
    assert _k(cap + 4) in watch._ALERT_STATE, "最新键必须保留"
