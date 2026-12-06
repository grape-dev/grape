"""守卫：仓库级 QA 技能包的「标准域审查」口径一致性（Issue #6076 / 用户管理域 + arch_ 两条流水线）。

锁三件事：
1. 两个仓库技能包都带 references/standards-review.md，且逐字节相同（技能包独立打包，无跨包 include，
   改判据只改一份会静默漂移）；
2. 两个 SKILL.md 都含「标准域审查」小节，且正文引用该 reference；
3. qa-user-mgmt 的收尾示例必须显式带 standards 字段（该链无 runbook 承载字段口径）；
4. frontmatter name 与目录名一致（上传/派发按名字解析）。
"""
import os

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
QA_DIR = os.path.join(ROOT, ".grape", "skills", "qa", "code-quality")
PACKAGES = {
    "qa-user-mgmt": "qa",        # 派生自 official qa（VCS API 通道）
    "qa-cli-arch": "qa-cli",     # 派生自 repo qa-cli（grape CLI 通道）
}
STANDARDS_HEADING = "## 标准域审查"


def _skill_md(name: str) -> str:
    with open(os.path.join(QA_DIR, name, "SKILL.md"), encoding="utf-8") as f:
        return f.read()


def _standards_ref(name: str) -> str:
    with open(os.path.join(QA_DIR, name, "references", "standards-review.md"),
              encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("name", sorted(PACKAGES))
def test_package_has_standards_section_and_reference(name):
    assert os.path.isdir(os.path.join(QA_DIR, name)), f"仓库技能包缺失: {name}"
    body = _skill_md(name)
    assert body.count(STANDARDS_HEADING) == 1, f"{name}: 标准域审查小节重复或缺失"
    assert "references/standards-review.md" in body, f"{name}: 未引用判定表"
    ref = _standards_ref(name)
    for token in ("S1", "S7", "standards", "required", "missing", "verified"):
        assert token in ref, f"{name}: abilities 判定表缺 {token}"
    assert "src/kernel/auth_sdk/" in ref and "src/domains/runtime/vcs/" in ref, \
        f"{name}: 判定表缺 grape 实测路径族"


def test_standards_reference_identical_across_packages():
    contents = {n: _standards_ref(n) for n in PACKAGES}
    a, b = contents["qa-user-mgmt"], contents["qa-cli-arch"]
    assert a == b, "两份 standards-review.md 已漂移：改判据必须同步两个包（无跨包 include）"


@pytest.mark.parametrize("name", sorted(PACKAGES))
def test_frontmatter_name_matches_dir(name):
    head = _skill_md(name).split("---")[1]
    assert f"name: {name}" in head, f"{name}: frontmatter name 与目录名不一致"


def test_user_mgmt_completion_example_carries_standards():
    """该链无 runbook，字段口径必须钉在 SKILL.md 里，否则 agent 自拟键名。"""
    body = _skill_md("qa-user-mgmt")
    assert '"standards"' in body, "qa-user-mgmt: 收尾示例缺 standards 字段"
    for key in ("required", "families", "checks", "missing", "verified"):
        assert key in body, f"qa-user-mgmt: 收尾示例缺 standards.{key}"


def test_derived_packages_do_not_carry_baseline_name():
    """派生包不得残留母包名字，否则上传/派发按名解析会撞官方包。"""
    for name, parent in PACKAGES.items():
        body = _skill_md(name)
        head = body.split("---")[1]
        assert f"name: {parent}\n" not in head, f"{name}: frontmatter 仍是母包名 {parent}"