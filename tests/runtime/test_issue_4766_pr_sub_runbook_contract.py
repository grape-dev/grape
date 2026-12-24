import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_RUNBOOKS = (
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/"
    "references/architecture-guardian-3-runbook.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian/"
    "references/architecture-review-runbook.md",
    ".grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md",
    ".grape/skills/qa/auto-testing/grape-skill-validator/"
    "references/validator-runbook.md",
)

_SKILLS = (
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/SKILL.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian/SKILL.md",
)

_BARE_ISSUE_ID = re.compile(
    r'pending-review\s+--issue_id\s+"?\$\{?GRAPE_ISSUE_ID\}?"?')
_PSEUDO_CLAIM = re.compile(r"GRAPE_ISSUE_ID`?\s*(为|是)伪 id")
_BARE_REVIEW_CALL = re.compile(
    r"grape issues review-(?:pass|reject)(?!\s+--issue_id)\s+--json")

_CONTINUATION_DOCS = (
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/"
    "references/architecture-guardian-3-runbook.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/SKILL.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian/"
    "references/architecture-review-runbook.md",
    ".grape/skills/qa/ai-coding-review/grape-architecture-guardian/SKILL.md",
    ".grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md",
    ".grape/skills/qa/code-quality/qa-cli/references/grape-cli-reference.md",
    ".grape/skills/qa/auto-testing/grape-skill-validator/"
    "references/validator-runbook.md",
)


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_runbooks_dispatch_pending_review_on_pr_ticket_carrier():
    for rel in _RUNBOOKS:
        text = _read(rel)
        assert "GRAPE_PR_TICKET_ID" in text, f"{rel} 未说明 PR-only 载体 GRAPE_PR_TICKET_ID"
        assert "REVIEW_ISSUE_ID=" in text, f"{rel} 未按载体解析置点 issue_id"
        assert '--issue_id "$REVIEW_ISSUE_ID"' in text, (
            f"{rel} 置点未使用解析后的 REVIEW_ISSUE_ID")
        assert not _BARE_ISSUE_ID.search(text), (
            f"{rel} 仍直接用 GRAPE_ISSUE_ID 置点（PR-only 为空 → 400）")
        assert not _PSEUDO_CLAIM.search(text), (
            f"{rel} 仍把 GRAPE_ISSUE_ID 描述为伪 id")


def test_skill_main_entries_dispatch_pending_review_on_pr_ticket_carrier():
    for rel in _SKILLS:
        text = _read(rel)
        assert "GRAPE_PR_TICKET_ID" in text, f"{rel} 未声明 PR-only 载体 GRAPE_PR_TICKET_ID"
        assert "$PR_NUMBER" in text, f"{rel} 未给出 PR-only 置点用 $PR_NUMBER"
        assert not _BARE_ISSUE_ID.search(text), (
            f"{rel} 仍直接用 GRAPE_ISSUE_ID 置点（PR-only 为空 → 400）")
        assert not _PSEUDO_CLAIM.search(text), (
            f"{rel} 仍把 GRAPE_ISSUE_ID 描述为伪 id")


def test_continuations_carry_issue_id_and_resolve_next_round():
    for rel in _CONTINUATION_DOCS:
        text = _read(rel)
        assert 'status get --issue_id "$GRAPE_PR_TICKET_ID"' in text, (
            f"{rel} 未给出下一轮按 GRAPE_PR_TICKET_ID 解析续接 id 的方式")
        assert "CONTINUE_ISSUE_ID" in text, (
            f"{rel} 未区分同轮 PLACED_ISSUE_ID 与下一轮重新解析的续接 id")
        assert not _BARE_REVIEW_CALL.search(text), (
            f"{rel} 的 review-pass/review-reject 缺 --issue_id")


def test_qa_cli_skill_documents_pr_only_carrier():
    text = _read(".grape/skills/qa/code-quality/qa-cli/SKILL.md")
    assert "GRAPE_PR_TICKET_ID" in text
    assert "PR 无关联 Issue 场景不注入" in text
