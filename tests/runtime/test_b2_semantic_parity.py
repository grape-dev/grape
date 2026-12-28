import pytest

from src.kernel.agent_roles import (
    ROLE_GENERATOR,
    ROLE_RELEASER,
    ROLE_VALIDATOR,
    role_to_legacy,
    to_role,
)


LEGACY_STAGE_ROWS = {
    "issue_opened": {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "issue_comment": {"vod": "vod", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "issue", "done": ""},
    "issue_updated": {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "issue_labeled": {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "pull_request_opened": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_updated": {"vod": "issue", "issue": "issue", "coding": "qa", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_merged": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "sre", "sre": "sre", "pending_review": "", "done": ""},
    "note_hook_pr": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_review": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
}


def _resolve_with_stage(monkeypatch, stage, owner, event_type="issue_comment"):
    import src.api.session_store as ss
    import src.domains.runtime.pipeline.event_pipeline as ep

    monkeypatch.setattr(ep, "resolve_issue_id", lambda payload: "IK-8029")
    monkeypatch.setattr(ep, "is_native_issue_ident", lambda value: False)
    monkeypatch.setattr(ss, "get_issue_stage_read",
                        lambda repo_key, issue_id: ({"stage": stage, "owner_agent": owner}, False))
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.comment_semantic_routing.classify_comment",
        lambda text, **kwargs: {})
    return ep._resolve_issue_stage_agent("gitcode:o/r", event_type, {}, "issue")


def test_remediation_role_is_generator():
    from src.kernel.agent_roles import REMEDIATION_ROLE

    assert REMEDIATION_ROLE == ROLE_GENERATOR


def test_stage_matrix_values_are_roles():
    from src.domains.runtime.pipeline.event_pipeline import _STAGE_EVENT_AGENT_MAP

    for evt, row in LEGACY_STAGE_ROWS.items():
        assert set(_STAGE_EVENT_AGENT_MAP[evt]) == set(row)
        for stage, old in row.items():
            assert _STAGE_EVENT_AGENT_MAP[evt][stage] == (to_role(old) if old else "")


def test_pending_review_owner_uses_review_owner_roles(monkeypatch):
    assert _resolve_with_stage(monkeypatch, "pending_review", "code") == "coding"
    assert _resolve_with_stage(monkeypatch, "pending_review", "custom") == ""


def test_review_owner_role_set_matches_legacy_owners():
    from src.kernel.agent_roles import REVIEW_OWNERS

    assert {to_role(v) for v in ("vod", "issue", "coding", "qa", "sre")} == set(REVIEW_OWNERS)


def test_org_dispatch_sre_node_role_and_legacy_paths():
    from src.domains.mgmt.org_dispatch import _is_sre_node

    assert _is_sre_node({"id": "release"}) is True
    assert _is_sre_node({"tag": "deploy-ops"}) is True
    assert _is_sre_node({"id": "iac-sre"}) is True
    assert _is_sre_node({"id": "coding"}) is False


@pytest.mark.parametrize("node", [{"id": "release"}, {"id": "iac-sre"}, {"id": "deploy-ops"}])
def test_scene_precheck_terminal_sre_skip_role_and_legacy(monkeypatch, node):
    import src.domains.runtime.scene_precheck as sp

    monkeypatch.setattr(sp, "load_precheck_config",
                        lambda: {"enforce": True, "fail_open": False})
    monkeypatch.setattr(sp, "_check_structure",
                        lambda nodes, cfg, problems: problems.append(
                            {"node_tag": str(nodes[-1].get("tag") or nodes[-1].get("id"))}))
    monkeypatch.setattr(sp, "_check_nodes", lambda *args, **kwargs: None)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_pipeline_config",
                        lambda *args, **kwargs: {"scene_id": "scene-8029", "nodes": [node]})

    out = sp.precheck_scene("scene-8029", "gitcode:o/r", skip_terminal_sre=True)

    assert out["ok"] is True
    assert out["problems"] == []


def test_sre_merge_exempt_stage_sets_are_role_based():
    from src.domains.runtime import sre_merge_exempt as se

    assert ROLE_VALIDATOR in se._EXEMPT_STAGE_ROLES
    assert "pending_review" in se._EXEMPT_PHASES
    assert ROLE_GENERATOR in se._EXEMPT_INACTIVE_STAGE_ROLES
    assert to_role("test") in se._EXEMPT_STAGE_ROLES


def test_merged_pr_release_pending_routes_to_release_legacy(monkeypatch):
    import src.api.session_store as ss
    import src.domains.runtime.pipeline.event_pipeline as ep

    monkeypatch.setattr(ep, "is_native_issue_ident", lambda value: False)
    monkeypatch.setattr(ep, "resolve_pr_issue_id", lambda *args, **kwargs: "8029")
    monkeypatch.setattr(ep, "_merged_release_pending", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        ss, "get_issue_stage_read",
        lambda repo_key, issue_id: ({"stage": "coding", "owner_agent": "coding"}, False))
    assert ep._resolve_issue_stage_agent(
        "gitcode:o/r", "pull_request_merged", {}, "issue") == "sre"

    monkeypatch.setattr(
        ss, "get_issue_stage_read",
        lambda repo_key, issue_id: ({"stage": "pending_review", "owner_agent": ""}, False))
    assert ep._resolve_issue_stage_agent(
        "gitcode:o/r", "pull_request_merged", {}, "issue") == "sre"


def test_deploy_target_skip_membership_is_role_based():
    from src.api.a2a_skip_nodes import DEPLOY_TARGET_AGENTS, is_legal_forward_skip

    assert DEPLOY_TARGET_AGENTS == ("sre",)
    nodes = [
        {"id": "vod", "next": "issue"},
        {"id": "issue", "next": "coding"},
        {"id": "coding", "next": "deploy"},
        {"id": "deploy", "next": "done"},
    ]
    assert is_legal_forward_skip(nodes, "vod", "deploy", labels=["deploy"]) is True


def test_a2a_default_target_node_is_entry_role_legacy():
    from src.domains.runtime import a2a_dispatch as ad
    from src.kernel.agent_roles import ENTRY_ROLE

    assert ad._DEFAULT_TARGET_NODE == role_to_legacy(ENTRY_ROLE) == "vod"
    assert to_role(ad._DEFAULT_TARGET_NODE) == ENTRY_ROLE


def test_attachment_consumer_gate_uses_context_consumer_role(monkeypatch):
    import src.kernel.prompt_builder as pb

    calls = []

    def _collect(*args, **kwargs):
        calls.append(args)
        return {}

    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_comment_files_all",
                        _collect)
    pb._COMMENT_FILE_CACHE.clear()
    assert pb._collect_comment_files_for_injection(
        "gitcode:o/r", "o", "r", "1", "code") == ""
    assert len(calls) == 1

    calls.clear()
    pb._COMMENT_FILE_CACHE.clear()
    assert pb._collect_comment_files_for_injection(
        "gitcode:o/r", "o", "r", "1", "qa") == ""
    assert calls == []


def test_attachment_injection_gate_uses_context_consumer_role(monkeypatch):
    import src.kernel.prompt_builder as pb

    calls = []
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda *args, **kwargs: [])
    monkeypatch.setattr(pb, "_collect_user_images_for_injection",
                        lambda *args, **kwargs: calls.append("ui") or "")
    monkeypatch.setattr(pb, "_collect_comment_media_for_injection",
                        lambda *args, **kwargs: "")
    monkeypatch.setattr(pb, "_collect_comment_files_for_injection",
                        lambda *args, **kwargs: "")
    pb._inject_attachments_by_role(
        [], "gitcode:o/r", "#1", "code")
    assert calls == ["ui"]


def test_attachment_gate_uses_context_consumer_aliases(monkeypatch):
    import src.kernel.prompt_builder as pb

    calls = []
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_comment_files_all",
                        lambda *args, **kwargs: calls.append(args) or {})
    for agent_type in ("vod", "issue", "coding", "sync", "plan", "code"):
        calls.clear()
        pb._COMMENT_FILE_CACHE.clear()
        pb._collect_comment_files_for_injection(
            "gitcode:o/r", "o", "r", "1", agent_type)
        assert len(calls) == 1, agent_type
    for agent_type in ("qa", "sre", "deploy", "release", "test"):
        calls.clear()
        pb._COMMENT_FILE_CACHE.clear()
        pb._collect_comment_files_for_injection(
            "gitcode:o/r", "o", "r", "1", agent_type)
        assert calls == [], agent_type


def test_write_repo_agent_membership_uses_repo_writers():
    from src.domains.mgmt.public import is_write_repo_agent

    assert is_write_repo_agent("code") is True
    assert is_write_repo_agent("deploy") is True
    assert is_write_repo_agent("plan") is False
    assert is_write_repo_agent("qa") is False


def test_routing_entry_outputs_legacy_agent_value():
    import src.api.routing as routing

    assert routing.get_domain_agent("issue_opened") == "vod"
    assert routing.get_agent_skill_map()["issue_opened"] == "vod"


def test_resume_issue_defaults_owner_and_stage_to_coding_legacy(monkeypatch):
    import src.domains.runtime.issues_center as issues_center
    from src.api.terminal_disposition import resume_issue

    captured = {}

    def _resume(repo_key, issue_number, stage, owner_agent):
        captured.update(stage=stage, owner_agent=owner_agent)
        return True

    monkeypatch.setattr(issues_center, "resume_issue_from_manual", _resume)
    assert resume_issue("gitcode:o/r", "8029") is True
    assert captured == {"stage": "coding", "owner_agent": "coding"}


def test_task_type_required_nodes_role_values_and_legacy_outputs(monkeypatch):
    from src.domains.runtime import task_type_routing as ttr

    assert ttr.TASK_TYPE_REQUIRED_NODES == {
        "deploy-verify": (ROLE_RELEASER,),
        "fix": (ROLE_GENERATOR,),
        "release": (ROLE_RELEASER,),
    }
    assert ttr.required_nodes_for_title("[fix] x") == ("coding",)
    assert ttr.required_nodes_for_title("[release] x") == ("sre",)

    monkeypatch.setattr(
        ttr, "scene_nodes",
        lambda *args, **kwargs: [{"id": "vod"}, {"id": "issue"}, {"id": "code"}, {"id": "release"}])
    fix_check = ttr.check_scene_for_task("[fix] x", "scene-8029")
    assert fix_check["ok"] is True
    assert fix_check["required"] == ["coding"]
    release_check = ttr.check_scene_for_task("[release] x", "scene-8029")
    assert release_check["ok"] is True
    assert release_check["required"] == ["sre"]