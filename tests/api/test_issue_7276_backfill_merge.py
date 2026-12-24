"""Issue #7276：自动化任务回填 PR 受控合并通道。

锁四条：
- 白名单内同任务回填 PR → 2xx，响应带 backfill 结构；
- 白名单外文件 / 白名单外 base / 未配置白名单 → 仍 403（原有保护不弱化）；
- 未配置白名单时不读取变更文件、不写审计（行为与现状一致）；
- 放行/拦截均落 outbound_ledger 审计。
"""
import os

import pytest
from fastapi import HTTPException

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_7276_backfill_merge.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import src.api.git_repo_api as gra
from src.api.git_repo_api import PRMergeBody, merge_pull

_SESSION_KEY = "task:t-7276"
_USER = {
    "id": "u-7276",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": _SESSION_KEY,
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}
_OWNER = "example-user"
_REPO = "demo"
_PR = 112


def _detail(base_ref="weekly-mys"):
    return {"number": _PR, "issues": [{"number": 102}],
            "head": {"sha": "reviewed-head"}, "base": {"ref": base_ref}}


def _run_merge(monkeypatch, calls, *, pr_detail=None, files=None, complete=True,
               gate="passed"):
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gra, "_fetch_pull_detail",
                        lambda *a, **k: pr_detail if pr_detail is not None else _detail())
    monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: _SESSION_KEY)
    monkeypatch.setattr(gra, "_dispatch_base_snapshot", lambda *a, **k: "")
    monkeypatch.setattr(gra, "_pre_merge_qa_gate", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_post_merge_verdict_comment",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr("src.api.merge_readiness.evaluate_merge_readiness",
                        lambda *a, **k: {"verdict": "ready", "missing": [],
                                         "warnings": [], "summary": "ready"})

    def _fake_files(owner, repo, number, p, token):
        calls["files"] += 1
        if isinstance(files, Exception):
            raise files
        return (files if files is not None else [{"filename": "delivery.json"}],
                len(files or []), complete)

    monkeypatch.setattr(gra, "_pull_files_fetch_all", _fake_files)
    monkeypatch.setattr(gra, "_vcs_req",
                        lambda *a, **k: {"merged": True, "sha": "merge-sha"})
    monkeypatch.setattr("src.api.merge_gate.run_merge_gate",
                        lambda *a, **k: {"decision": gate,
                                         "hard_hits": {"src/app.py": 1} if gate == "blocked" else {}})
    monkeypatch.setattr("src.api.merge_gate.run_post_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.record_gate_log",
                        lambda *a, **k: calls["gate_logs"].append(a))
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound",
                        lambda provider, repo_key, content_type, content_id, **kw:
                        calls["audit"].append({"content_type": content_type,
                                               "content_id": content_id, **kw}) or True)
    return merge_pull(_OWNER, _REPO, _PR, PRMergeBody(), user=dict(_USER), p="gitcode")


def _calls():
    return {"files": 0, "audit": [], "gate_logs": []}


def test_whitelist_inside_backfill_merges_with_structured_reply(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json,publish.json")
    calls = _calls()
    resp = _run_merge(monkeypatch, calls, files=[{"filename": "delivery.json"}])
    assert resp["merged"] is True
    assert resp["backfill"]["allowed"] is True
    assert "weekly-*" in resp["backfill"]["whitelist_hit"]
    assert "delivery.json" in resp["backfill"]["whitelist_hit"]
    assert resp["backfill"]["audit_ref"].startswith("pr_merge_backfill_allowed:")
    assert [a["content_type"] for a in calls["audit"]].count(
        "pr_merge_backfill_allowed") == 1
    assert calls["audit"][0]["origin_task"] == _SESSION_KEY


def test_file_outside_whitelist_still_denied(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json,publish.json")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "delivery.json"},
                                              {"filename": "src/app.py"}])
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"
    assert any(a["content_type"] == "pr_merge_backfill_denied" for a in calls["audit"])


def test_base_outside_whitelist_still_denied(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json,publish.json")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, pr_detail=_detail(base_ref="main"))
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"


def test_unconfigured_whitelist_denies_without_reading_files_or_auditing(monkeypatch):
    monkeypatch.delenv("GRAPE_BACKFILL_MERGE_WHITELIST", raising=False)
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"
    assert calls["files"] == 0
    assert calls["audit"] == []


def test_incomplete_changed_files_fail_closed(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "delivery.json"}], complete=False)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"


def test_renamed_old_path_outside_whitelist_still_denied(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json,publish.json")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[
            {"filename": "delivery.json", "previous_filename": "src/app.py",
             "status": "renamed"}])
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "agent_self_merge_denied"
    assert any(a["content_type"] == "pr_merge_backfill_denied" for a in calls["audit"])
    assert not any(a["content_type"] == "pr_merge_backfill_allowed" for a in calls["audit"])


def test_allowed_audit_deferred_until_merge_succeeds(monkeypatch):
    monkeypatch.setenv("GRAPE_BACKFILL_MERGE_WHITELIST",
                       "weekly-*: delivery.json")
    calls = _calls()
    with pytest.raises(HTTPException) as ei:
        _run_merge(monkeypatch, calls, files=[{"filename": "delivery.json"}],
                   gate="blocked")
    assert ei.value.status_code == 409
    assert not any(a["content_type"] == "pr_merge_backfill_allowed" for a in calls["audit"])


def test_whitelist_parser_supports_multiple_rules():
    os.environ["GRAPE_BACKFILL_MERGE_WHITELIST"] = "weekly-*,dev: *.json;main: *.md"
    try:
        rules = gra._backfill_merge_rules()
    finally:
        os.environ.pop("GRAPE_BACKFILL_MERGE_WHITELIST", None)
    assert rules == [(["weekly-*", "dev"], ["*.json"]), (["main"], ["*.md"])]
