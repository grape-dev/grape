# -*- coding: utf-8 -*-
"""Issue #6020：源 Issue 关闭后需求卡片自动收口。

覆盖：开关默认关闭/仓库级优先场景级、资格判定（在跑节点/代码产物/状态）、
收口动作与留痕、事件唯一键幂等、事件接入点守卫顺序。
"""
import contextlib
import inspect
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime import issue_closed_autoclose as ac


def _fake_meta(store):
    def _get(key):
        return store.get(key, "")

    def _set(key, value):
        store[key] = value

    return _get, _set


def _patch_meta_read(monkeypatch, store):
    from src.domains.runtime import meta_switch
    monkeypatch.setattr(meta_switch, "_read", _fake_meta(store)[0])


def _patch_meta_write(monkeypatch, store):
    from src.domains.runtime import meta_switch
    monkeypatch.setattr(meta_switch, "_write", _fake_meta(store)[1])


def test_switch_default_off(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    assert ac.is_enabled("gitcode:o/r", "scene-1") is False


def test_repo_switch_overrides_scene(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    ac.set_scene_switch("scene-1", True)
    ac.set_repo_switch("gitcode:o/r", False)
    assert ac.is_enabled("gitcode:o/r", "scene-1") is False


def test_scene_switch_used_when_repo_unset(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    ac.set_scene_switch("scene-1", True)
    assert ac.is_enabled("gitcode:o/r", "scene-1") is True


def test_switch_off_preserves_existing_close(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    called = []
    monkeypatch.setattr(ac, "_cancel_card", lambda *a: called.append(a) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 7, {})
    assert out["enabled"] is False and out["skip_existing_close"] is False
    assert called == []


def test_enabled_eligible_cancels_and_traces(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (True, "eligible"))
    cancelled = {}
    monkeypatch.setattr(ac, "_cancel_card",
                        lambda rk, num, key: cancelled.update({"rk": rk, "num": num, "key": key}) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 7, {"payload": {"object_attributes": {"updated_at": "t1"}}})
    assert out["applied"] is True and out["skip_existing_close"] is True
    assert cancelled["rk"] == "gitcode:o/r" and cancelled["num"] == 7
    # 幂等：同一事件键重复到达 → 短路，不再收口
    out2 = ac.handle_issue_closed_event("gitcode:o/r", 7, {"payload": {"object_attributes": {"updated_at": "t1"}}})
    assert out2["applied"] is False and out2["skip_existing_close"] is True
    assert out2["reason"] == "duplicate"


def test_enabled_but_active_node_skips(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (False, "active_pipeline_node"))
    called = []
    monkeypatch.setattr(ac, "_cancel_card", lambda *a: called.append(a) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 8, {})
    assert out["applied"] is False and out["skip_existing_close"] is False
    assert out["reason"] == "active_pipeline_node" and called == []


def test_enabled_but_code_artifact_skips(monkeypatch):
    store = {}
    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (False, "code_artifact"))
    out = ac.handle_issue_closed_event("gitcode:o/r", 9, {})
    assert out["applied"] is False and out["reason"] == "code_artifact"


def test_check_eligibility_status_and_nodes(monkeypatch):
    monkeypatch.setattr(ac, "_issue_status", lambda *a: "completed")
    assert ac.check_eligibility("gitcode:o/r", 1) == (False, "status_completed")

    monkeypatch.setattr(ac, "_issue_status", lambda *a: "active")
    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: True)
    assert ac.check_eligibility("gitcode:o/r", 1)[0] is False

    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: False)
    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: True)
    assert ac.check_eligibility("gitcode:o/r", 1)[1] == "code_artifact"

    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: False)
    assert ac.check_eligibility("gitcode:o/r", 1) == (True, "eligible")


def test_cancel_card_updates_status_and_records_disposition(monkeypatch):
    executed = {}

    class _Cur:
        rowcount = 1

        def execute(self, sql, params):
            executed["sql"] = sql
            executed["params"] = params

    class _DB:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda domain=None: (_DB(), contextlib.nullcontext()))
    recorded = {}
    monkeypatch.setattr(
        "src.api.terminal_disposition.record_disposition",
        lambda rk, num, action, detail: recorded.update(
            {"rk": rk, "num": num, "action": action, "detail": detail}))

    n = ac._cancel_card("gitcode:o/r", 11, "key-1")
    assert n == 1
    assert "status='cancelled'" in executed["sql"]
    assert executed["params"][0] == ac.AUTOCLOSE_COMPLETED_REASON
    assert recorded["action"] == "auto_cancel"
    assert recorded["detail"]["source"] == ac.AUTOCLOSE_SOURCE
    assert recorded["detail"]["event_key"] == "key-1"


def test_event_key_varies_with_close_time():
    k1 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "a"}}})
    k2 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "b"}}})
    assert k1 and k2 and k1 != k2


def test_pipeline_autoclose_entry_is_single_reachable_hook():
    """真实入口必须唯一，且在「无路由早退」之前，且不受历史事件重放误触发。"""
    from src.domains.runtime.pipeline import event_pipeline
    src = inspect.getsource(event_pipeline)
    call_marker = "_ac = _maybe_autoclose_issue_closed("
    assert src.count(call_marker) == 1, "自动收口只允许一个真实调用点"
    hook_at = src.index(call_marker)
    early_return_at = src.index("if not agent_type:\n        _reason")
    assert hook_at < early_return_at, "自动收口入口必须在无路由早退之前"
    # replay=True 是历史事件重放，不得取消当前活跃卡片。
    assert "if event_type == ISSUE_CLOSED and not replay:" in src


def _run_issue_closed(monkeypatch, store, eligible=True):
    """走真实 run_pipeline：GitCode Issue Hook close 归一为 issue_closed。"""
    import json
    import src.domains.runtime.pipeline.event_pipeline as ep

    _patch_meta_read(monkeypatch, store)
    _patch_meta_write(monkeypatch, store)
    monkeypatch.setattr(ac, "check_eligibility",
                        lambda *a: (True, "eligible") if eligible else (False, "active_pipeline_node"))
    cancelled = []
    monkeypatch.setattr(ac, "_cancel_card",
                        lambda rk, num, key: cancelled.append((rk, num, key)) or 1)
    payload = {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i6020"},
        "object_attributes": {"iid": 42, "number": 42, "action": "close",
                              "state": "closed", "title": "closed"},
        "user": {"username": "human_user"},
    }
    raw = json.dumps(payload).encode()
    ep.run_pipeline(raw, {"X-GitCode-Event": "Issue Hook"},
                    account="test/i6020", repo_key_override="gitcode:test/i6020")
    return cancelled


def test_run_pipeline_reaches_autoclose_when_switch_on(monkeypatch):
    store = {f"{ac._SWITCH_PREFIX}:repo:gitcode:test/i6020": "1"}
    cancelled = _run_issue_closed(monkeypatch, store, eligible=True)
    assert cancelled and cancelled[0][:2] == ("gitcode:test/i6020", 42)


def test_run_pipeline_switch_off_does_not_cancel(monkeypatch):
    cancelled = _run_issue_closed(monkeypatch, {}, eligible=True)
    assert cancelled == []


def test_run_pipeline_active_node_does_not_cancel(monkeypatch):
    store = {f"{ac._SWITCH_PREFIX}:repo:gitcode:test/i6020": "1"}
    cancelled = _run_issue_closed(monkeypatch, store, eligible=False)
    assert cancelled == []

def test_meta_set_verifies_persistence(monkeypatch):
    """底层 set_meta_value 吞异常时，写入方必须回读自检并显式失败（#487 口径）。"""
    from src.domains.runtime import meta_switch
    monkeypatch.setattr(meta_switch, "set_meta_value_any", lambda k, v: None)
    monkeypatch.setattr(meta_switch, "_read", lambda k: "")
    import pytest

    with pytest.raises(RuntimeError, match="not persisted"):
        meta_switch.set_repo(ac._SWITCH_PREFIX, "gitcode:o/r", True)
    # 域内入口必须把同一次失败透出去，不能吞掉后回「保存成功」
    with pytest.raises(RuntimeError, match="not persisted"):
        ac.set_repo_switch("gitcode:o/r", True)


def test_eligibility_only_active_or_processing(monkeypatch):
    """只有处理中僵尸卡片可自动取消；待审核/失败/暂停态不越权收口。"""
    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: False)
    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: False)
    for st in ("pending_review", "failed", "awaiting_input", "completed", "cancelled"):
        monkeypatch.setattr(ac, "_issue_status", lambda *a, _s=st: _s)
        assert ac.check_eligibility("gitcode:o/r", 1) == (False, f"status_{st}")
    for st in ("active", "processing"):
        monkeypatch.setattr(ac, "_issue_status", lambda *a, _s=st: _s)
        assert ac.check_eligibility("gitcode:o/r", 1) == (True, "eligible")


class _FakeVcsClient:
    def __init__(self, branches=None, prs=None, branches_error=False,
                 branches_truncated=False, prs_error=False):
        self._branches = branches or []
        self._prs = prs or []
        self._branches_error = branches_error
        self._branches_truncated = branches_truncated
        self._prs_error = prs_error

    def list_branches(self, max_pages=5, with_truncation=False):
        if self._branches_error:
            raise RuntimeError("branch list failed")
        return self._branches, self._branches_truncated

    def list_prs(self, state="all", head="", max_pages=20):
        if self._prs_error:
            return {"error": "pr list failed"}
        return self._prs


def _patch_vcs(monkeypatch, client):
    import src.domains.runtime.issues_center as issues_center
    monkeypatch.setattr(ac, "_has_local_artifact", lambda *a: False)
    monkeypatch.setattr(issues_center, "_pr_vcs_client", lambda *a: client)


def _patch_push_ledger(monkeypatch, rows):
    """真实 SQLite 台账：只放 push 事件，验证 ``_has_local_artifact`` 的 SQL 与边界。"""
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (repo_key TEXT, issue_id TEXT, event_type TEXT, "
        "payload TEXT, title TEXT)")
    conn.executemany(
        "INSERT INTO events (repo_key, issue_id, event_type, payload, title) "
        "VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    monkeypatch.setattr("src.kernel.owner_db.db_pair",
                        lambda domain=None: (conn, contextlib.nullcontext()))
    return conn


def test_has_local_artifact_fix_branch_push(monkeypatch):
    """CONTRIBUTING 允许任意前缀；fix/issue-{N}-<desc> 必须识别为代码产物。"""
    _patch_push_ledger(monkeypatch, [(
        "gitcode:o/r", "", "push",
        '{"ref": "refs/heads/fix/issue-42-resolve", "commits": []}', "")])
    assert ac._has_local_artifact("gitcode:o/r", 42) is True


def test_has_local_artifact_prefix_number_does_not_match(monkeypatch):
    """issue 6 不得被 issue-6020 / issue-61 的 push 台账误判为已有产物。"""
    _patch_push_ledger(monkeypatch, [
        ("gitcode:o/r", "", "push", '{"ref": "refs/heads/feat/issue-6020-x"}', ""),
        ("gitcode:o/r", "", "push", '{"ref": "refs/heads/feat/issue-61-fix"}', ""),
    ])
    assert ac._has_local_artifact("gitcode:o/r", 6) is False
    assert ac._has_local_artifact("gitcode:o/r", 6020) is True
    assert ac._has_local_artifact("gitcode:o/r", 61) is True


def test_has_local_artifact_quoted_ref_boundary(monkeypatch):
    """payload 中 ref 以引号结束（issue-{N}"）也必须命中，不能被数字边界误杀。"""
    _patch_push_ledger(monkeypatch, [(
        "gitcode:o/r", "", "push", '{"ref": "refs/heads/feat/issue-42"}', "")])
    assert ac._has_local_artifact("gitcode:o/r", 42) is True


def test_has_code_artifacts_fix_branch_with_suffix(monkeypatch):
    """分支探针不硬编码 feat/；fix/issue-{N}-<desc> 也要识别。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[{"name": "fix/issue-42-crash"}]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_branch_with_suffix(monkeypatch):
    """CONTRIBUTING §2.2 分支 feat/issue-{N}-<desc> 必须被识别为代码产物。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[{"name": "feat/issue-42-auto-close"}]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_exact_branch(monkeypatch):
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[{"name": "feat/issue-42"}]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_pr_by_source_branch(monkeypatch):
    """分支已删（merge 后常态）但 PR head.ref 仍带 issue 前缀 → 有产物。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[],
        prs=[{"number": 1, "head": {"ref": "feat/issue-42-some-fix"}}]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_gitlab_merge_request(monkeypatch):
    """GitLab 方言查 merge_requests，按 source_branch 前缀关联 Issue。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[],
        prs=[{"iid": 7, "source_branch": "feat/issue-42-gitlab"}]))
    assert ac.has_code_artifacts("gitlab:o/r", 42) is True


def test_has_code_artifacts_branch_error_still_queries_prs(monkeypatch):
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches_error=True,
        prs=[{"head": {"ref": "feat/issue-42-x"}}]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_no_artifact(monkeypatch):
    _patch_vcs(monkeypatch, _FakeVcsClient(branches=[], prs=[]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is False


def test_has_code_artifacts_prefix_boundary_not_confused(monkeypatch):
    """issue 1 不得误命中 issue 10 的产物。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[{"name": "feat/issue-10-fix"}],
        prs=[{"head": {"ref": "feat/issue-10-fix"}}]))
    assert ac.has_code_artifacts("gitcode:o/r", 1) is False


def test_has_code_artifacts_truncated_and_miss_is_inconclusive(monkeypatch):
    """分支列表被截断且未命中 → 无法判定，按「有产物」保守跳过。"""
    _patch_vcs(monkeypatch, _FakeVcsClient(
        branches=[{"name": "feat/issue-99-x"}], branches_truncated=True, prs=[]))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_has_code_artifacts_pr_query_error_is_inconclusive(monkeypatch):
    _patch_vcs(monkeypatch, _FakeVcsClient(branches=[], prs_error=True))
    assert ac.has_code_artifacts("gitcode:o/r", 42) is True


def test_autoclose_put_success_writes_audit(monkeypatch):
    """R2 CS-03（QA C3 回归）：PUT 开关保存成功后必须落
    repos_issue_closed_autoclose_set 审计（成功才记，失败不记）。"""
    import src.api.deps as deps
    import src.domains.mgmt.routes.repos as repos
    from src.domains.runtime import meta_switch

    store = {}
    monkeypatch.setattr(
        meta_switch, "set_repo",
        lambda prefix, repo, enabled: store.__setitem__((prefix, repo), enabled))
    monkeypatch.setattr(
        meta_switch, "get_repo",
        lambda prefix, repo: store.get((prefix, repo)))
    monkeypatch.setattr(repos, "_resolve_scene_recommend_repo_key",
                        lambda owner, repo, provider="": f"gitcode:{owner}/{repo}")
    # A9：仓库级写端点先过仓库访问鉴权，测试用户须是托管仓成员。
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:owner/repo"}])

    audits = []
    monkeypatch.setattr(repos, "log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw)))

    body = repos.IssueClosedAutocloseBody(enabled=True)
    out = repos.set_issue_closed_autoclose(
        "owner", "repo", body, provider="", user={"id": 42, "auth_type": "jwt"})
    assert out["ok"] is True and out["enabled"] is True
    assert len(audits) == 1
    event_type, kw = audits[0]
    assert event_type == "repos_issue_closed_autoclose_set"
    assert kw["user_id"] == 42 and kw["operator_id"] == 42
    assert kw["detail"] == {"repo_key": "gitcode:owner/repo",
                           "scene_id": "", "enabled": True}
