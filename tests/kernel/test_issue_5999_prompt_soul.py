# -*- coding: utf-8 -*-
"""Issue #5999：prompt_builder Soul 注入（AC3）+ 老场景 prompt 不变（AC5）。"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

_SOUL = "你是我的编码搭档\n优先给出可执行 diff 🚀"


def _evt():
    return {"type": "a2a_event", "repository": "grape-dev/grape",
            "repo_key": "gitcode:grape-dev/grape", "source": "gitcode",
            "payload": {}, "issue_id": "5999", "actor": "tester"}


def _build(**kw):
    from src.kernel.prompt_builder import build_devops_agent_prompt
    return build_devops_agent_prompt(_evt(), [], "", kw.pop("skills", []),
                                     agent_type=kw.pop("agent_type", "coding"), **kw)


def test_soul_section_position_and_delimiters():
    p = _build(soul=_SOUL, soul_name="我的编码伙伴")
    assert "## Soul: 我的编码伙伴" in p
    assert "<<<SOUL_BEGIN>>>" in p and "<<<SOUL_END>>>" in p
    assert _SOUL in p
    i_role = p.index("## Role Definition")
    i_soul = p.index("## Soul:")
    i_contract = p.index("## Task Completion")
    assert i_role < i_soul < i_contract, "Soul 应位于 Role Definition 之后、输出契约之前"


def test_soul_only_has_no_skill_reference_but_keeps_platform_contract():
    p = _build(soul=_SOUL, agent_type="qa")
    assert "## Skill:" not in p
    assert "{{SKILL_DIR}}" not in p
    assert "SKILL.md" not in p or "your current skill / Soul" in p
    # 平台契约仍在：7 条 SECURITY + 输出契约 + 收尾流程
    for i in range(1, 8):
        assert f"\n{i}. " in p
    assert "## SECURITY (MUST FOLLOW):" in p
    assert "## Task Completion" in p
    assert "your current skill / Soul" in p
    assert "## Soul Boundary (MUST FOLLOW)" in p


def test_soul_does_not_replace_role_or_output_contract():
    p = _build(soul=_SOUL)
    assert "You are a DevOps operations assistant." in p
    assert "NEVER write any token into files, logs, or comments." in p
    assert "Case 1: The skill provides `grape tasks complete`" in p


def test_no_soul_prompt_unchanged_surface():
    """AC5：无 Soul 时输出契约原措辞与位置不变（老场景逐字节口径的守卫用例）。"""
    from src.kernel.prompt_builder import _build_output_contract
    p = _build(skills=["coding-cli-1"])
    assert "## Soul:" not in p
    assert "Soul Boundary" not in p
    assert "your current skill (SKILL.md)" in p
    assert "your current skill / Soul" not in p
    assert "## Skill: coding-cli-1" in p
    assert "{{SKILL_DIR}}/coding-cli-1/SKILL.md" in p
    # 输出契约本体（无 soul）保持旧字符串
    oc = _build_output_contract("gitcode:grape-dev/grape")
    assert "follow the closing flow of your current skill (SKILL.md)." in oc
    assert "skill / Soul" not in oc


def test_empty_skills_role_definition_does_not_crash():
    from src.kernel.prompt_builder import build_role_definition
    text = build_role_definition(skills=[], agent_type="sre", repo_key="gitcode:o/r")
    assert "## SECURITY (MUST FOLLOW):" in text
    assert "MEDIA EXCEPTION" in text


def test_soul_with_skill_keeps_skill_section_and_appends_soul():
    p = _build(skills=["coding-cli-1"], soul="追加人格", soul_name="附加")
    assert "## Skill: coding-cli-1" in p
    assert "## Soul: 附加" in p
    assert p.index("## Skill:") < p.index("## Soul:") < p.index("## Task Completion")
