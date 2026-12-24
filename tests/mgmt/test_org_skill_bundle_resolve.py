from __future__ import annotations

import os
from pathlib import Path

import pytest

ORG_SKILLS = ("org-intake-cli", "org-dispatch-cli", "org-aggregate-cli")
ROOT = Path(__file__).resolve().parents[2]


def test_official_agent_types_covers_org_directory():
    import src.kernel.config as cfg

    assert "org" in cfg._OFFICIAL_AGENT_TYPES


@pytest.mark.parametrize("skill", ORG_SKILLS)
def test_resolve_org_skill_hits_repo_bundle(skill):
    from src.kernel.config import resolve_official_skill_path

    resolved = resolve_official_skill_path(skill)
    assert resolved, f"{skill} 官方内置包未解析到"
    assert Path(resolved).is_file()
    expected = ROOT / ".grape" / "skills" / "org" / skill / "SKILL.md"
    assert Path(resolved) == expected


def test_resolve_scans_org_group_only(tmp_path, monkeypatch):
    import src.kernel.config as cfg

    skills_root = tmp_path / "skills"
    for rel in (
        "org/demo-org/SKILL.md",
        "custom/demo-org/SKILL.md",
        "repo/demo-repo/SKILL.md",
    ):
        target = skills_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# demo\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "SKILLS_DIR", str(skills_root))
    monkeypatch.setattr(cfg, "CONFIG_DIR", str(tmp_path / "configs"))

    assert Path(cfg.resolve_official_skill_path("demo-org")) == (
        skills_root / "org" / "demo-org" / "SKILL.md"
    )
    assert cfg.resolve_official_skill_path("demo-repo") == ""


@pytest.mark.parametrize("skill", ORG_SKILLS)
def test_materialize_fallback_uses_org_bundle(skill, tmp_path, monkeypatch):
    from src.domains.runtime.engine import skill_materialize as sm

    skills_root = tmp_path / ".skills"
    skills_root.mkdir()
    res = sm.materialize_skill_with_fallback(
        str(skills_root), skill, lambda: ("none", "skill zip unavailable"))
    assert res["status"] == "fallback", res
    assert os.path.isfile(os.path.join(str(skills_root), skill, "SKILL.md"))
    refs = os.listdir(os.path.join(str(skills_root), skill, "references"))
    assert refs, "官方包 references 必须完整落盘"


@pytest.mark.parametrize("skill", ORG_SKILLS)
def test_verify_materializable_accepts_org_bundle_without_db_row(skill, monkeypatch):
    from src.domains.runtime.engine.service import verify_skill_materializable
    import src.domains.mgmt.user.db as user_db

    monkeypatch.setattr(user_db, "resolve_skill_id", lambda *a, **k: 0)
    ok, reason, sid = verify_skill_materializable(skill, skill_id=0)
    assert ok is True, reason
    assert reason == "official skill bundle ok"
    assert sid == 0
