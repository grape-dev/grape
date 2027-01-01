"""Issue #7954：GitLab list_prs state 方言归一化与 open MR 预检降级。

覆盖：
1. GitLab `list_prs(state="open")` 请求 `/merge_requests?state=opened`，其余值透传；
2. GitHub/GitCode/Gitee 仍透传 `state=open`；
3. GitLab open MR 预检 200（无 open MR）不产生 vcs_error，未声明目标分支时派发闸放行；
4. open MR 预检失败透传真实响应原因（状态/详情形态）。
"""
from __future__ import annotations

import types

import pytest

from src.domains.runtime.vcs.api_client import VcsApiClient


def _client(provider, dialect, monkeypatch, response=None):
    c = VcsApiClient(provider, "tok", "group-a", "demo-a")
    monkeypatch.setattr(
        c, "_platform_card",
        lambda: types.SimpleNamespace(dialect=dialect, issue_search=False))
    seen = []

    def fake_request(method, path, *a, **kw):
        seen.append(path)
        return [] if response is None else response
    monkeypatch.setattr(c, "_request", fake_request)
    return c, seen


def test_gitlab_list_prs_maps_open_to_opened(monkeypatch):
    c, seen = _client("gitlab", "gitlab", monkeypatch)
    assert c.list_prs(state="open") == []
    assert seen
    assert "/projects/group-a%2Fdemo-a/merge_requests" in seen[0]
    assert "state=opened&" in seen[0]


@pytest.mark.parametrize("state", ["all", "closed", "merged", "locked"])
def test_gitlab_list_prs_passes_other_states_through(monkeypatch, state):
    c, seen = _client("gitlab", "gitlab", monkeypatch)
    assert c.list_prs(state=state) == []
    assert seen and f"state={state}&" in seen[0]


@pytest.mark.parametrize("provider", ["gitcode", "gitee", "github"])
def test_other_dialects_keep_state_open(monkeypatch, provider):
    c, seen = _client(provider, "github", monkeypatch)
    assert c.list_prs(state="open") == []
    assert seen and seen[0].startswith("/repos/group-a/demo-a/pulls")
    assert "state=open&" in seen[0]


def test_open_pr_precheck_200_no_vcs_error_and_gate_proceeds(monkeypatch):
    from src.domains.runtime.vcs import api_client as api_mod
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha
    from src.domains.runtime.pipeline.dispatch_closure import (
        evaluate_target_base_sha_gate,
    )

    calls = []

    class _Client:
        def list_prs(self, state="all", **kwargs):
            calls.append(state)
            return []

    monkeypatch.setattr(repogit, "_branch_lookup_token", lambda repo_key: "tok")
    monkeypatch.setattr(api_mod, "create_client", lambda repo_key, tok: _Client())

    precheck = repogit.resolve_issue_open_pr_base("gitlab:group-a/demo-a", "7954")
    assert calls == ["open"]
    assert precheck["error"] == ""

    resolved = resolve_target_base_sha(
        "gitlab:group-a/demo-a", issue_number="7954",
        open_pr_resolver=lambda repo_key, issue_number: precheck)
    assert resolved["target_base_sha"] == ""
    assert resolved["target_base_sha_unresolved"] is True
    assert resolved["target_base_sha_error"] == "target_branch_unresolved"
    assert evaluate_target_base_sha_gate(
        resolved, agent_name="coding")["proceed"] is True


def test_open_pr_precheck_failure_carries_real_reason(monkeypatch):
    from src.domains.runtime.vcs import api_client as api_mod
    from src.domains.runtime.engine import repogit

    class _Client:
        def list_prs(self, state="all", **kwargs):
            return {"error": "HTTP 400", "status_code": 400,
                    "detail": '{"message":"state does not have a valid value"}'}

    monkeypatch.setattr(repogit, "_branch_lookup_token", lambda repo_key: "tok")
    monkeypatch.setattr(api_mod, "create_client", lambda repo_key, tok: _Client())

    out = repogit.resolve_issue_open_pr_base("gitlab:group-a/demo-a", "7954")
    assert out["error"].startswith("open_pr_precheck_unavailable: ")
    assert "HTTP 400" in out["error"]
    assert "state does not have a valid value" in out["error"]
