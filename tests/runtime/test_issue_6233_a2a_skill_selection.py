import os
import tempfile

from unittest.mock import patch

import pytest

from src.domains.runtime.engine import a2a_skill_selection as sel
from src.domains.runtime.engine.skill_materialize import (
    verify_skill_execution_consistency,
)


@pytest.fixture(autouse=True)
def _context_named_on(monkeypatch):
    monkeypatch.setenv(getattr(sel, "CONTEXT_NAMED_ENV",
                                 "GRAPE_A2A_CONTEXT_NAMED_SKILL"), "1")


def _resolve_ok(name, sid=0, **kwargs):
    name = name or "flywheel-gate"
    return {"skill_id": int(sid or 42), "skill_name": name,
            "skill_path": name, "degraded": False, "skill_source": "skill_id"}


def test_explicit_skill_id_wins_over_bound():
    with patch("src.domains.mgmt.public.resolve_skill_dispatch",
               side_effect=_resolve_ok):
        out = sel.select_target_skill(
            {"skill_id": 42, "skill": "flywheel-gate"},
            "节点绑定 flywheel-review", "gitcode:o/r")
    assert out["skill_name"] == "flywheel-gate"
    assert out["skill_id"] == 42
    assert out["origin"] == sel.ORIGIN_EXPLICIT


def test_context_named_registered_skill_is_selected():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-gate"}), \
            patch("src.domains.mgmt.public.resolve_skill_dispatch",
                  side_effect=_resolve_ok):
        out = sel.select_target_skill(
            {}, "flywheel-gate 接办后续审查", "gitcode:o/r")
    assert out["skill_name"] == "flywheel-gate"
    assert out["origin"] == sel.ORIGIN_CONTEXT_NAMED


def test_self_reported_source_skill_is_not_a_target():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-persist"}), \
            patch("src.domains.mgmt.public.resolve_skill_dispatch",
                  side_effect=_resolve_ok):
        out = sel.select_target_skill(
            {}, "flywheel-persist: no candidates, hand off to issue triage",
            "gitcode:o/r")
    assert out["origin"] == "" and out["skill_id"] == 0


def test_context_named_off_by_default_keeps_node_binding(monkeypatch):
    monkeypatch.delenv(getattr(sel, "CONTEXT_NAMED_ENV",
                                "GRAPE_A2A_CONTEXT_NAMED_SKILL"), raising=False)
    context = "target_skill=named-skill (repo .grape/skills/auto/, v1.0.0)"
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"named-skill"}), \
            patch("src.domains.mgmt.public.resolve_skill_dispatch",
                  side_effect=_resolve_ok):
        out = sel.select_target_skill({}, context, "gitcode:example/demo")
    assert out["origin"] == "" and out["skill_id"] == 0


def test_explicit_marker_beats_other_named_skill_in_handoff():
    context = "目标技能 flywheel-gate 接办后续审查，勿用 flywheel-review"
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-gate", "flywheel-review"}), \
            patch("src.domains.mgmt.public.resolve_skill_dispatch",
                  side_effect=_resolve_ok):
        out = sel.select_target_skill({}, context, "gitcode:o/r")
    assert out["skill_name"] == "flywheel-gate"
    assert out["origin"] == sel.ORIGIN_CONTEXT_NAMED


def test_weak_candidate_requires_leading_token():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-review"}):
        out = sel.select_target_skill(
            {}, "沿用 flywheel-review", "gitcode:o/r")
    assert out["origin"] == ""


def test_repo_unresolved_context_name_falls_back():
    def _unresolved(name, sid=0, **kwargs):
        return {"skill_id": 0, "skill_name": name, "skill_path": name,
                "degraded": True, "skill_source": "unresolved"}

    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-gate"}), \
            patch("src.domains.mgmt.public.resolve_skill_dispatch",
                  side_effect=_unresolved):
        out = sel.select_target_skill(
            {}, "flywheel-gate 接办后续审查", "gitcode:o/r")
    assert out["origin"] == ""


def test_unregistered_context_skill_falls_back_empty():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value=set()):
        out = sel.select_target_skill(
            {}, "unknown-skill 接办", "gitcode:o/r")
    assert out == {"skill_name": "", "skill_id": 0, "skill_path": "",
                   "origin": "", "reason": ""}


def test_ambiguous_context_names_fall_back_empty():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-gate", "flywheel-review"}):
        out = sel.select_target_skill(
            {}, "flywheel-gate 接办 与 flywheel-review 接办", "gitcode:o/r")
    assert out["origin"] == ""


def test_no_named_skill_keeps_bound_fallback():
    out = sel.select_target_skill({}, "普通交办，无技能名", "gitcode:o/r")
    assert out["skill_name"] == "" and out["origin"] == ""

def test_later_sentence_mention_not_picked():
    with patch("src.domains.runtime.public.skill_names_active_scoped",
               return_value={"flywheel-gate"}):
        out = sel.select_target_skill(
            {}, "普通交办。之后可以参考 flywheel-gate。", "gitcode:o/r")
    assert out["origin"] == ""


def _make_skill_dir(tmp: str, name: str) -> str:
    root = os.path.join(tmp, ".skills")
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# skill\n")
    return root


def test_consistency_marks_context_named_source():
    with tempfile.TemporaryDirectory() as tmp:
        root = _make_skill_dir(tmp, "flywheel-gate")
        sv = verify_skill_execution_consistency(
            "flywheel-gate", root, skill_origin="context_named")
    assert sv["ok"] is True
    assert sv["source"] == "context_named"


def test_consistency_marks_bound_source_without_origin():
    with tempfile.TemporaryDirectory() as tmp:
        root = _make_skill_dir(tmp, "flywheel-review")
        sv = verify_skill_execution_consistency("flywheel-review", root)
    assert sv["ok"] is True
    assert sv["source"] == "bound"
