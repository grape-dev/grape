"""Autopilot prompt must not impose a blanket VCS write ban.

Autopilot tasks are generic: some skills (e.g. user-feedback triage) create
issues as their deliverable. A wrapper-level directive that forbids touching
VCS objects therefore contradicts the bound skill, so the prompt only asks for
the structured findings block and leaves VCS operations to the skill.

The org-analysis path keeps its own scoped "no Issue/PR" instruction for its
analysis-only deliverable; that section is unrelated to this wrapper ban.
"""

from src.domains.runtime.engine import scheduler

_BANNED_WRAPPER_DIRECTIVE = "不要操作 GitCode Issue"


def _task(**overrides):
    task = {
        "name": "demo task",
        "instruction": "collect feedback",
        "skill_name": "demo-skill",
        "custom_fields": "",
        "work_branch": "",
    }
    task.update(overrides)
    return task


def test_normal_autopilot_prompt_has_no_vcs_write_ban():
    prompt = scheduler._build_autopilot_prompt(
        _task(), "gitcode:demo/repo", "demo/repo")
    assert _BANNED_WRAPPER_DIRECTIVE not in prompt
    assert "findings" in prompt


def test_org_analysis_prompt_keeps_only_its_scoped_instruction():
    prompt = scheduler._build_autopilot_prompt(
        _task(skill_name="org-repo-analyzer"), "gitcode:demo/org", "demo/org")
    assert _BANNED_WRAPPER_DIRECTIVE not in prompt
    assert "不要创建 Issue/PR" in prompt


def test_findings_block_is_still_requested():
    prompt = scheduler._build_autopilot_prompt(
        _task(), "gitcode:demo/repo", "demo/repo")
    assert "<!-- autopilot-findings" in prompt
    assert "## 输出格式要求" in prompt