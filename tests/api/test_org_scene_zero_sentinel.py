# -*- coding: utf-8 -*-
"""Guard: org_id sentinel '0' must not turn a plain scene into an org scene.

`devops_pipeline_scene.org_id` stores the legacy SQLite boolean sentinel '0' for
"no organization".  `bool('0')` is True in Python, so treating the raw column as
truthy makes every plain scene look org-scoped; combined with a non-org repo the
entry check then rejects the request with "org requirement must use both org repo
and org scene" and issue creation fails for every concrete scene.

D105-15 already established the convention (`issues_center.py`: `"" if str(org_id)
== "0" else str(org_id)`); this module pins the entry check to the same rule.
"""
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
    # Keep template-source probing deterministic (no ambient devops DB rows).
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.scene_is_org_scoped",
        lambda sid: org_scoped,
    )


def _plain_repo():
    return {"repo_key": RK, "org_id": "", "is_org_repo": 0}


def test_zero_sentinel_scene_is_not_org_scene(monkeypatch):
    """org_id='0' (legacy sentinel) + plain repo must be allowed."""
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "0"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_zero_float_sentinel_scene_is_not_org_scene(monkeypatch):
    """Numeric-flavoured sentinel '0.0' behaves the same as '0'."""
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "0.0"},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_empty_scene_id_still_short_circuits(monkeypatch):
    """Smart recommendation (no scene_id) keeps the historical bypass."""
    _patch_lookups(monkeypatch, _plain_repo(), {"scene_type": "", "org_id": ""})
    assert org_context.validate_org_scene_entry(RK, "", ORG_ID) == {"is_org": False}


def test_personal_org_scene_is_not_org_scene(monkeypatch):
    """Personal pipeline scenes carry the personal org id; they must not block issue creation."""
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "99"},
        org_row={"org_id": "99", "is_personal": 1},
    )
    assert org_context.validate_org_scene_entry(RK, "default", "99") == {"is_org": False}


def test_real_org_scene_still_rejected_on_plain_repo(monkeypatch):
    """A scene that really belongs to an org must still be refused (no relaxation)."""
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
    # Failure side is the repo, so the hint must point at the repo, not the scene.
    assert "仓库不是组织仓库" in message
    assert "请改用组织仓库" in message


def test_plain_repo_with_template_org_scene_message_mentions_template_source(monkeypatch):
    """Issue #5485: org scene via template source must not tell users to switch scene.

    A plain repo + official org template has an empty local scene_type, so the old
    message printed scene_type=未设置 and advised "换用组织场景" -- the opposite of the
    real cause (repo is not an org repo). The effective decision source must be shown.
    """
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
    """Org repo + plain scene stays usable even when scene_type is unset.

    `2026-12-05` allows org repos to run plain scenes; an empty scene_type is a plain
    scene, so the entry must pass rather than demand an org scene.
    """
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": "", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_scene_type_org_is_case_and_whitespace_insensitive(monkeypatch):
    """Issue #5485: align with pipeline_config's .strip().lower() == "org" rule."""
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
    """Issue #5485: a standard scene carrying a team-org org_id stays plain.

    backfill_org_id_by_repo writes ownership org_id onto every scene row; that must
    not upgrade a standard scene under a team org into an org scene (which would 400
    every ordinary repo + ordinary scene combination).
    """
    _patch_lookups(
        monkeypatch,
        _plain_repo(),
        {"scene_type": "standard", "org_id": "42"},
        org_row={"org_id": "42", "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_org_repo_with_team_org_plain_scene_is_allowed(monkeypatch):
    """Org repo + ordinary scene keeps running even after ownership org_id backfill.

    `2026-12-05` allows an org repo to use a plain scene; a team-org `org_id` on the
    scene row is ownership, not an org-entry marker, so the entry must stay plain.
    """
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(
        monkeypatch,
        binding,
        {"scene_type": "standard", "org_id": ORG_ID},
        org_row={"org_id": ORG_ID, "is_personal": 0},
    )
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}


def test_org_scene_with_org_repo_passes(monkeypatch):
    """org repo + org scene of the same org still passes the entry check."""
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
    """组织仓库允许普通场景（2026-12-05 修订：组织级同样支持通用开发）。

    此前「组织仓库 + 普通场景」被当成不成对组合 400「组织需求必须同时使用组织
    仓库与组织场景」，导致组织仓库里选「通用开发」无法建单。
    """
    binding = {"repo_key": RK, "org_id": ORG_ID, "is_org_repo": 1}
    _patch_lookups(monkeypatch, binding, {"scene_type": "standard", "org_id": ""})
    assert org_context.validate_org_scene_entry(RK, "default", ORG_ID) == {"is_org": False}
