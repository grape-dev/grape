import pytest
from fastapi import HTTPException

from src.api import org_context

RK = "gitcode:acme/hello-calculator"
ORG_ID = "42"


def _patch_lookups(monkeypatch, binding, scene_meta, org_row=None, org_scoped=False):
    from src.domains.mgmt.user import org_db

    monkeypatch.setattr(org_db, "get_managed_repo_binding", lambda rk: binding)
    monkeypatch.setattr(org_db, "get_org", lambda oid: org_row or {})
    monkeypatch.setattr(org_context, "_org_scene_metadata", lambda sid, rk: scene_meta)
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.scene_is_org_scoped",
        lambda sid: org_scoped,
    )


def _plain_repo():
    return {"repo_key": RK, "org_id": "", "is_org_repo": 0}


def test_zero_sentinel_scene_is_not_org_scene(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "0"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_zero_float_sentinel_scene_is_not_org_scene(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "0.0"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_empty_scene_id_still_short_circuits(monkeypatch):
    _patch_lookups(monkeypatch, _plain_repo(), {"scene_type": "", "org_id": ""})
    assert org_context.validate_org_scene_entry(RK, "", ORG_ID) == {"is_org": False}


def test_personal_org_scene_is_not_org_scene(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "99"},
        org_row={"org_id": "99", "is_personal": 1},
    )
    assert org_context.validate_org_scene_entry(RK, "default", "99") == {"is_org": False}


def test_real_org_scene_still_rejected_on_plain_repo(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "org", "org_id": "7"},
    )
    with pytest.raises(HTTPException) as exc:
        org_context.validate_org_scene_entry(RK, "default", ORG_ID)
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "INVALID_ORG_CONTEXT"
    message = exc.value.detail["message"]
    assert "is_org_repo=0" in message
    assert "scene_type=org" in message
    assert "is_org_scene=1" in message
    assert "仓库不是组织仓库" in message
    assert "请改用组织仓库" in message


def test_plain_repo_with_template_org_scene_message_mentions_template_source(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "", "org_id": ""},
        org_scoped=True,
    )
    with pytest.raises(HTTPException) as exc:
        org_context.validate_org_scene_entry(RK, "default", ORG_ID)
    message = exc.value.detail["message"]
    assert exc.value.detail["error_code"] == "INVALID_ORG_CONTEXT"
    assert "is_org_repo=0" in message
    assert "scene_type=未设置" in message
    assert "is_org_scene=1（模板来源）" in message
    assert "仓库不是组织仓库" in message
    assert "请改用组织仓库" in message
    assert "请换用组织场景" not in message


def test_org_repo_with_empty_scene_type_is_allowed(monkeypatch):
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": "", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_scene_type_org_is_case_and_whitespace_insensitive(monkeypatch):
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": " ORG ", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "org_repo_key": RK, "org_scene_id": "default"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {
        "is_org": True,
        "org_id": ORG_ID,
        "repo_key": RK,
        "scene_id": "default",
    }


def test_team_org_owned_plain_scene_is_not_org_scene(monkeypatch):
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "42"},
        org_row={"org_id": "42", "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_org_repo_with_team_org_plain_scene_is_allowed(monkeypatch):
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": "standard", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_org_scene_with_org_repo_passes(monkeypatch):
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": "org", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "org_repo_key": RK, "org_scene_id": "default"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {
        "is_org": True,
        "org_id": ORG_ID,
        "repo_key": RK,
        "scene_id": "default",
    }


def test_standard_scene_allowed_on_org_repo(monkeypatch):
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(monkeypatch, binding, {"scene_type": "standard", "org_id": ""})
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}
