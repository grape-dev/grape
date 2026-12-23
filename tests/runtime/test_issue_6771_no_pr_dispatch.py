"""Issue #6771：无 PR 派发卡的基线解析出口与运行环境就绪区分。

覆盖：
1. `pr_number=0`/`"0"`/`"#0"` 归一为「无 PR」，纯逻辑不产 `invalid_pr_number`；
2. 构建 sha 权威时按分支 tip 解析目标 base；
3. 派发入口对字符串 `"0"` 与数字 `0` 行为一致（非建 PR 卡仍不写快照）；
4. 解析端点接受 `pr_number=0` 并回写快照；
5. 携 `task_id` 时 `spec_ready` 与 `environment_ready` 独立，且回读 commit binding。
"""
from __future__ import annotations

import pytest

RK = "gitcode:owner/repo"
SHA_TIP = "b" * 40
BRANCH = "weekly-mys"


def _tip_resolver(monkeypatch):
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(
        repogit, "resolve_branch_tip_sha",
        lambda repo_key, branch, token="": {
            "sha": SHA_TIP, "ref": branch, "source": "api:branch_tip", "error": ""})


# ---------------------------------------------------------------- normalization


def test_normalize_pr_ref_no_pr():
    from src.domains.runtime.engine.a2a_sha_authority import normalize_pr_ref

    for value in (None, "", 0, "0", "#0", "  0 "):
        assert normalize_pr_ref(value) == ""
    assert normalize_pr_ref(12) == "12"
    assert normalize_pr_ref("#257") == "257"
    # 非法非数字保持原值，交由下游显式拒绝，不静默当成无 PR。
    assert normalize_pr_ref("abc") == "abc"
    assert normalize_pr_ref(-1) == "-1"


def test_build_payload_pr_zero_uses_branch_tip_without_invalid_pr(monkeypatch):
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    _tip_resolver(monkeypatch)
    for pr in (0, "0"):
        out = build_sha_authority_payload(
            "建 PR 派发", pr, RK, "coding", capture_base=True,
            target_branch=BRANCH)
        assert out["target_base_sha"] == SHA_TIP
        assert out["target_base_sha_source"] == "api:branch_tip"
        assert out["target_base_sha_unresolved"] is False
        assert not out.get("delivery_sha_error")


def test_dispatch_string_zero_behaves_like_int_zero(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _tip_resolver(monkeypatch)
    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._target_branch_for_base_sha",
        lambda *a, **k: BRANCH)
    # 非建 PR 卡（qa）pr_number="0"：不解析 base，Issue #7177 起显式标 not_applicable。
    payload = {"issue_number": "6771", "context": "QA 审查", "pr_number": "0"}
    evt = {"payload": payload, "issue_id": "#6771"}
    fields = apply_a2a_sha_authority(RK, 0, "qa", evt, payload)
    assert fields["target_base_sha_not_applicable"] is True
    assert fields["target_base_sha_source"] == "not_applicable"
    assert fields["target_base_sha_unresolved"] is False
    assert payload["target_base_sha_unresolved"] is False
    assert "GRAPE_TARGET_BASE_SHA" not in evt.get("_env_extra", {})


# ---------------------------------------------------------------- endpoint


class _Scope:
    resolved = True
    repo_key = RK
    probe_key = RK
    attempted_keys = (RK,)
    resolution_source = "explicit"

    def error(self):
        return None


def _patch_endpoint(monkeypatch, latest_event=None):
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope",
                        lambda repository: _Scope())
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(
        webhook, "_a2a_base_sha_latest_event",
        lambda repo_key, issue_query="", pr_query="", event_seq=0:
        latest_event if latest_event is not None else {})

    merged = {}

    def _merge(seq, extra):
        merged.update({"seq": seq, **extra})
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", _merge)
    return webhook, merged


def test_endpoint_accepts_pr_zero_and_backfills(monkeypatch):
    webhook, merged = _patch_endpoint(
        monkeypatch, latest_event={"seq": 7, "payload": {"target_base_sha_unresolved": True}})
    _tip_resolver(monkeypatch)

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="6771", pr_number=0,
        target_branch=BRANCH)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    assert out["ok"] is True
    assert out["spec_ready"] is True
    assert out["target_base_sha"] == SHA_TIP
    assert out["pr_number"] == ""
    assert out["backfilled"] is True
    assert merged["target_base_sha_unresolved"] is False


def test_endpoint_rejects_non_numeric_pr(monkeypatch):
    webhook, _ = _patch_endpoint(monkeypatch)
    from fastapi import HTTPException

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="6771", pr_number="abc")
    with pytest.raises(HTTPException) as ei:
        webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert ei.value.status_code == 400


def test_endpoint_task_readiness_separate_from_base(monkeypatch):
    webhook, _ = _patch_endpoint(
        monkeypatch, latest_event={"seq": 7, "payload": {}})
    monkeypatch.setattr(
        webhook, "_a2a_task_anchor",
        lambda task_id: {"repo_key": RK, "issue_id": "#6771",
                         "agent_type": "coding", "event_seq": 7})
    _tip_resolver(monkeypatch)
    from src.domains.runtime.engine import commit_binding

    monkeypatch.setattr(
        commit_binding, "commit_binding_view",
        lambda *a, **k: {"runtime_binding": "unverified",
                         "runtime_binding_reason": "task_sha_missing",
                         "runtime_binding_recovery": "go",
                         "workspace_id": "/ws", "task_sha": ""})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", task_id="t_1", target_branch=BRANCH)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    # 基线可解析（spec_ready）不代表运行环境就绪（environment_ready）。
    assert out["spec_ready"] is True
    assert out["environment_ready"] is False
    assert out["runtime_binding"] == "unverified"
    assert out["runtime_binding_reason"] == "task_sha_missing"

    monkeypatch.setattr(
        commit_binding, "commit_binding_view",
        lambda *a, **k: {"runtime_binding": "verified",
                         "runtime_binding_reason": "",
                         "runtime_binding_recovery": "",
                         "workspace_id": "/ws", "task_sha": SHA_TIP})
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert out["environment_ready"] is True
    assert out["task_sha"] == SHA_TIP


def test_endpoint_task_repo_mismatch_rejected(monkeypatch):
    webhook, _ = _patch_endpoint(monkeypatch)
    monkeypatch.setattr(
        webhook, "_a2a_task_anchor",
        lambda task_id: {"repo_key": "gitcode:other/repo", "issue_id": "#1",
                         "agent_type": "coding", "event_seq": 3})
    from fastapi import HTTPException

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", task_id="t_1", target_branch=BRANCH)
    with pytest.raises(HTTPException) as ei:
        webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)
    assert ei.value.status_code == 400