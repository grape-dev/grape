from __future__ import annotations

import json
import os

import pytest

RK = "gitcode:owner/repo"
BRANCH = "weekly-mys"
SHA_TIP = "b" * 40


def test_is_applicable_card_matrix():
    from src.kernel.sha_snapshot import is_applicable_card

    assert is_applicable_card("coding", {}) is True
    assert is_applicable_card("coding", {"pr_number": 0}) is True
    assert is_applicable_card("coding", {"delivery_mode": "code_pr"}) is True
    assert is_applicable_card("coding", {"target_base_sha_not_applicable": True}) is False
    for mode in ("workspace_artifact", "manual_publish", "deferred_pr", "dispatch_only"):
        assert is_applicable_card("coding", {"delivery_mode": mode}) is False, mode
    assert is_applicable_card("qa", {"pr_number": 12}) is True
    assert is_applicable_card("qa", {"pull_request": {"number": 12}}) is True
    assert is_applicable_card("qa", {"pr_number": "0"}) is False
    assert is_applicable_card("vod", {"issue_number": "7177"}) is False
    assert is_applicable_card("issue", {}) is False


def test_non_code_delivery_mode_clears_unresolved_base_sha(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._target_branch_for_base_sha",
        lambda *a, **k: BRANCH)
    payload = {"issue_number": "8476", "context": "workspace artifact card",
               "delivery_mode": "workspace_artifact", "pr_number": 0,
               "target_base_sha": SHA_TIP,
               "target_base_sha_unresolved": True,
               "target_base_sha_error": "no_base_sha"}
    evt = {"payload": payload, "issue_id": "#8476"}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha_not_applicable"] is True
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""
    assert payload["target_base_sha_unresolved"] is False
    assert payload["target_base_sha_error"] == ""


def test_base_sha_gate_allows_not_applicable_or_non_code_mode():
    from src.domains.runtime.pipeline.dispatch_closure import (
        evaluate_target_base_sha_gate, is_blocking)

    for payload in (
        {"target_base_sha_unresolved": True,
         "target_base_sha_error": "vcs_unreachable",
         "target_base_sha_not_applicable": True},
        {"target_base_sha_unresolved": True,
         "target_base_sha_error": "vcs_unreachable",
         "delivery_mode": "workspace_artifact"},
        {"target_base_sha_unresolved": True,
         "target_base_sha_error": "vcs_unreachable",
         "delivery_mode": "manual_publish"},
        {"target_base_sha_unresolved": True,
         "target_base_sha_error": "vcs_unreachable",
         "delivery_mode": "deferred_pr"},
    ):
        assert not is_blocking(evaluate_target_base_sha_gate(
            payload, agent_name="coding")), payload
    assert is_blocking(evaluate_target_base_sha_gate(
        {"target_base_sha_unresolved": True,
         "target_base_sha_error": "vcs_unreachable",
         "delivery_mode": "code_pr"}, agent_name="coding"))


def test_not_applicable_fields_clear_unresolved():
    from src.kernel.sha_snapshot import not_applicable_snapshot_fields

    fields = not_applicable_snapshot_fields(BRANCH)
    assert fields["target_base_sha"] == ""
    assert fields["target_base_ref"] == BRANCH
    assert fields["target_base_sha_source"] == "not_applicable"
    assert fields["target_base_sha_not_applicable"] is True
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""


def test_apply_document_card_writes_not_applicable_and_clears_inherited(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._target_branch_for_base_sha",
        lambda *a, **k: BRANCH)
    payload = {"issue_number": "7177", "context": "文档类单", "pr_number": 0,
               "target_base_sha": SHA_TIP,
               "target_base_sha_unresolved": True,
               "target_base_sha_error": "no_base_sha"}
    evt = {"payload": payload, "issue_id": "#7177"}
    fields = apply_a2a_sha_authority(RK, 0, "issue", evt, payload)

    assert fields["target_base_sha_not_applicable"] is True
    assert fields["target_base_sha_source"] == "not_applicable"
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""
    assert fields["target_base_sha"] == ""
    assert payload["target_base_sha_unresolved"] is False
    assert payload["target_base_sha_error"] == ""
    assert payload["target_base_sha"] == ""
    assert "GRAPE_TARGET_BASE_SHA" not in evt.get("_env_extra", {})


def test_needs_resolution_ignores_inherited_unresolved_for_non_code():
    from src.domains.runtime.a2a_dispatch import _needs_base_sha_resolution

    persisted = {"target_base_sha_unresolved": True,
                 "target_base_sha_error": "no_base_sha"}
    assert _needs_base_sha_resolution(
        {"issue_number": "7177"}, persisted, {}, BRANCH, "qa") is False


def test_resolve_not_applicable_short_circuits_resolvers():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    calls = []

    def _branch(repo_key, branch):
        calls.append(branch)
        return {"sha": SHA_TIP, "ref": branch, "source": "api:branch_tip"}

    def _open_pr(repo_key, issue_number):
        calls.append(issue_number)
        return {"base_sha": SHA_TIP, "base_ref": BRANCH}

    out = resolve_target_base_sha(
        RK, target_branch=BRANCH, issue_number="7177", not_applicable=True,
        branch_resolver=_branch, open_pr_resolver=_open_pr)
    assert out["target_base_sha_not_applicable"] is True
    assert out["target_base_sha_source"] == "not_applicable"
    assert out["target_base_ref"] == BRANCH
    assert calls == []


def test_code_card_resolution_unchanged(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(
        repogit, "resolve_branch_tip_sha",
        lambda repo_key, branch, token="": {
            "sha": SHA_TIP, "ref": branch, "source": "api:branch_tip", "error": ""})
    payload = {"issue_number": "7177", "context": "建 PR 派发",
               "pr_number": 0, "target_branch": BRANCH}
    evt = {"payload": payload, "issue_id": "#7177"}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_TIP
    assert fields["target_base_sha_source"] == "api:branch_tip"
    assert fields["target_base_sha_unresolved"] is False
    assert not fields.get("target_base_sha_not_applicable")
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_SHA"] == SHA_TIP


def test_prompt_renders_not_applicable_without_unresolved_warning():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "a2a_event",
        "repository": "owner/repo",
        "repo_key": RK,
        "issue_id": "#7177",
        "payload": {"target_base_sha_source": "not_applicable",
                    "target_base_sha_not_applicable": True,
                    "target_base_sha_unresolved": False},
    }
    prompt = build_devops_agent_prompt(evt, [], "", [], agent_type="issue")
    assert "not applicable" in prompt
    assert "downstream skips base resolution" in prompt
    assert "do NOT fall back to the live" not in prompt


def test_event_echo_surfaces_not_applicable():
    from src.domains.runtime.engine.a2a_sha_authority import build_event_sha_echo

    echo = build_event_sha_echo({
        "target_base_sha_source": "not_applicable",
        "target_base_sha_not_applicable": True,
        "target_base_sha_unresolved": False})
    assert echo is not None
    assert echo["target_base_sha_not_applicable"] is True
    assert echo["target_base_sha_source"] == "not_applicable"


def test_contract_not_applicable_mutually_exclusive():
    jsonschema = pytest.importorskip("jsonschema")
    root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
    with open(os.path.join(root, "contracts", "a2a_handoff.schema.json"),
              encoding="utf-8") as f:
        schema = json.load(f)

    base = {"agent": "issue",
            "payload": {"repository": "o/r", "issue_number": "7177"}}
    jsonschema.validate({
        **base,
        "payload": {**base["payload"], "target_base_sha_not_applicable": True,
                    "target_base_sha_unresolved": False,
                    "target_base_sha_error": "", "target_base_sha": ""},
    }, schema)

    for extra in (
            {"target_base_sha_unresolved": True},
            {"target_base_sha_error": "target_branch_unresolved"},
            {"target_base_sha": SHA_TIP}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({
                **base,
                "payload": {**base["payload"],
                            "target_base_sha_not_applicable": True, **extra},
            }, schema)