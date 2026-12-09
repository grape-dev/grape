"""Issue #5486 ①：组织技能包必须随 skills 子包进入发布产物。

release_pack 此前只打包 grape-skills 的 skills/，仓库内 .grape/skills/org 未下发，
部署实例技能目录停在旧快照。锁定 org 三包随 skills 子包一起打包。
"""
from __future__ import annotations

import importlib.util
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release_pack.py"

_spec = importlib.util.spec_from_file_location("release_pack_5486", SCRIPT)
assert _spec is not None and _spec.loader is not None
rp = importlib.util.module_from_spec(_spec)
sys.modules["release_pack_5486"] = rp
_spec.loader.exec_module(rp)

ORG_SKILLS = ("org-intake-cli", "org-dispatch-cli", "org-aggregate-cli")


def _make_tree(root: Path, skills_repo: Path) -> None:
    for skill in ORG_SKILLS:
        d = root / ".grape" / "skills" / "org" / skill
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("# " + skill, encoding="utf-8")
        (d / "references").mkdir()
        (d / "references" / "x.md").write_text("ref", encoding="utf-8")
    vod = skills_repo / "skills" / "vod" / "vod-skill"
    vod.mkdir(parents=True)
    (vod / "SKILL.md").write_text("# vod", encoding="utf-8")


def test_skill_pack_items_include_local_org_bundles(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    skills_repo = tmp_path / "grape-skills"
    _make_tree(root, skills_repo)
    monkeypatch.setattr(rp, "ROOT", str(root))
    monkeypatch.setattr(rp, "SKILLS_REPO", str(skills_repo))
    items = rp._skill_pack_items()
    arcs = {arc for _src, arc in items}
    for skill in ORG_SKILLS:
        assert f".grape/skills/org/{skill}" in arcs
    assert ".grape/skills/vod" in arcs


def test_pack_skills_tar_contains_org_bundles(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    skills_repo = tmp_path / "grape-skills"
    _make_tree(root, skills_repo)
    out_dir = tmp_path / "out"
    monkeypatch.setattr(rp, "ROOT", str(root))
    monkeypatch.setattr(rp, "SKILLS_REPO", str(skills_repo))
    monkeypatch.setattr(rp, "OUT_DIR", str(out_dir))
    out = rp.pack_skills("t5486")
    assert out, "skills 子包应生成"
    with tarfile.open(out, "r:gz") as tar:
        names = set(tar.getnames())
    for skill in ORG_SKILLS:
        assert f".grape/skills/org/{skill}/SKILL.md" in names


def test_pack_skills_still_emits_org_when_grape_skills_missing(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    _make_tree(root, tmp_path / "unused")
    missing_repo = tmp_path / "no-skills-repo"
    out_dir = tmp_path / "out"
    monkeypatch.setattr(rp, "ROOT", str(root))
    monkeypatch.setattr(rp, "SKILLS_REPO", str(missing_repo))
    monkeypatch.setattr(rp, "OUT_DIR", str(out_dir))
    out = rp.pack_skills("t5486")
    assert out, "grape-skills 缺失时仍应打包仓库本地 org 技能"
    with tarfile.open(out, "r:gz") as tar:
        assert ".grape/skills/org/org-intake-cli/SKILL.md" in set(tar.getnames())