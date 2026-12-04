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