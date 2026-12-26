import os
import sys

from src.kernel.config import SKILLS_DIR


def test_skill_path_resolution_top_level():
    skill_path = "sre/huawei-cloud"
    base_dir = os.path.join(SKILLS_DIR, skill_path) if skill_path else ""
    assert os.path.normpath(base_dir) == os.path.join(SKILLS_DIR, "sre", "huawei-cloud"), f"base_dir wrong: {base_dir}"
    assert os.path.isdir(base_dir), f"skill dir not found: {base_dir}"


def test_skill_path_resolution_nested():
    skill_path = "coding/iac-coding"
    base_dir = os.path.join(SKILLS_DIR, skill_path) if skill_path else ""
    assert os.path.normpath(base_dir) == os.path.join(SKILLS_DIR, "coding", "iac-coding")
    assert os.path.isdir(base_dir), f"skill dir not found: {base_dir}"


def test_old_logic_broken_for_top_level():
    skill_path = "huawei-cloud"
    old_base = os.path.dirname(skill_path) if skill_path else ""
    assert old_base == "", f"dirname should be empty for top-level skill, got: {old_base}"

    old_ref = os.path.join(old_base, "references")
    assert not os.path.isdir(old_ref), "old logic should NOT find references/"


def test_huawei_cloud_has_sub_skills():
    ref_dir = os.path.join(SKILLS_DIR, "sre", "huawei-cloud", "references")
    assert os.path.isdir(ref_dir), f"references dir not found: {ref_dir}"

    sub_dirs = []
    for entry in sorted(os.listdir(ref_dir)):
        entry_path = os.path.join(ref_dir, entry)
        if os.path.isdir(entry_path) and os.path.isfile(os.path.join(entry_path, "SKILL.md")):
            sub_dirs.append(entry)

    assert len(sub_dirs) >= 22, f"expected >=22 sub-skills, got {len(sub_dirs)}: {sub_dirs}"


def test_sub_skill_content_readable():
    sub_md = os.path.join(SKILLS_DIR, "sre", "huawei-cloud", "references", "huawei-ecs", "SKILL.md")
    assert os.path.isfile(sub_md), f"sub-skill SKILL.md not found: {sub_md}"

    with open(sub_md, encoding="utf-8") as f:
        content = f.read()
    assert "huawei-ecs" in content.lower(), "SKILL.md content missing skill name"
    assert "description:" in content, "SKILL.md missing frontmatter description"

    ref_subdir = os.path.join(SKILLS_DIR, "sre", "huawei-cloud", "references", "huawei-ecs", "references")
    if os.path.isdir(ref_subdir):
        ref_files = [f for f in os.listdir(ref_subdir) if os.path.isfile(os.path.join(ref_subdir, f))]
        assert len(ref_files) == 4, f"expected 4 ref files, got {len(ref_files)}: {ref_files}"


def test_other_skills_not_affected():
    ref_dir = os.path.join(SKILLS_DIR, "vod", "vod", "references")
    if not os.path.isdir(ref_dir):
        return

    sub_skill_dirs = []
    for entry in os.listdir(ref_dir):
        entry_path = os.path.join(ref_dir, entry)
        if os.path.isdir(entry_path) and os.path.isfile(os.path.join(entry_path, "SKILL.md")):
            sub_skill_dirs.append(entry)

    assert len(sub_skill_dirs) == 0, f"vod should have 0 sub-skills, got: {sub_skill_dirs}"
