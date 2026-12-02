"""Issue #5302：多平台 webhook 归一化对等（A 档）。

覆盖：
- Gitee issue 动词表 + action=merge；
- GitHub issue_comment + issue.pull_request → note_hook_pr，且 issue_id 不取 PR 号；
- issue_edit 台账/marker 的 description 回退链三形态；
- Gitee record_outbound 平台派生与多任务模式 body patch 端点。
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.domains.runtime.vcs.dialects import GitHubDialect
from src.domains.runtime.vcs.event_types import (
    ISSUE_ASSIGNED,
    ISSUE_COMMENT,
    ISSUE_LABELED,
    ISSUE_REOPENED,
    ISSUE_UPDATED,
    PR_COMMENT,
    PR_MERGED,
)
from src.domains.runtime.vcs import adapter


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("assign", ISSUE_ASSIGNED),
        ("unassign", ISSUE_ASSIGNED),
        ("label", ISSUE_LABELED),
        ("unlabel", ISSUE_LABELED),
        ("edit", ISSUE_UPDATED),
        ("reopen", ISSUE_REOPENED),
    ],
)
def test_gitee_issue_verbs_normalize(action, expected):
    payload = {
        "action": action,
        "repository": {"full_name": "oschina/grape"},
        "sender": {"login": "xiaoqiu"},
        "issue": {"number": 5, "title": "T1", "body": "b"},
    }
    evt = GitHubDialect().normalize(payload, "Issue Hook", "gitee")
    assert evt["type"] == expected


def test_gitee_merge_action_normalizes_to_merged():
    payload = {
        "action": "merge",
        "repository": {"full_name": "oschina/grape"},
        "sender": {"login": "xiaoqiu"},
        "pull_request": {"title": "MR1", "base": {"ref": "main"}},
    }
    evt = GitHubDialect().normalize(payload, "Merge Request Hook", "gitee")
    assert evt["type"] == PR_MERGED


def _github_pr_issue_comment():
    return {
        "action": "created",
        "repository": {"full_name": "octo/repo"},
        "sender": {"login": "reviewer"},
        "issue": {
            "number": 42,
            "title": "fix: #7 something",
            "pull_request": {"url": "https://api.github.com/repos/octo/repo/pulls/42"},
        },
        "comment": {"id": 99001, "body": "PTAL"},
    }


def test_github_pr_issue_comment_normalizes_to_note_hook_pr():
    payload = _github_pr_issue_comment()
    evt = GitHubDialect().normalize(payload, "issue_comment", "github")
    assert evt["type"] == PR_COMMENT

    raw = json.dumps(payload).encode()
    real = adapter.normalize_event(raw, "issue_comment", "github")
    assert real["type"] == PR_COMMENT


def test_github_pr_issue_comment_issue_id_is_not_pr_number():
    from src.domains.runtime.pipeline.event_pipeline import (
        _extract_pr_number,
        resolve_issue_id,
    )

    payload = _github_pr_issue_comment()
    assert resolve_issue_id(payload) == ""
    assert resolve_issue_id({**payload, "issue": {"number": 42, "title": "plain"}}) == "#42"
    assert _extract_pr_number(
        {"type": "note_hook_pr"}, payload, "note_hook_pr")[0] == "42"


def test_github_plain_issue_comment_stays_issue_comment():
    payload = {
        "action": "created",
        "repository": {"full_name": "octo/repo"},
        "sender": {"login": "reviewer"},
        "issue": {"number": 7, "title": "plain issue"},
        "comment": {"id": 99002, "body": "hi"},
    }
    assert GitHubDialect().normalize(payload, "issue_comment", "github")["type"] == ISSUE_COMMENT
    real = adapter.normalize_event(json.dumps(payload).encode(), "issue_comment", "github")
    assert real["type"] == ISSUE_COMMENT


def test_issue_edit_description_fallback_chain():
    from src.domains.runtime.pipeline.event_pipeline import _issue_description_text

    marker = "<!-- grape-auto-comment -->\nbody"
    assert _issue_description_text({
        "object_attributes": {"description": marker},
        "issue": {"body": "issue-body"},
        "changes": {"body": {"from": "old"}},
    }) == marker
    assert _issue_description_text({"issue": {"body": marker}}) == marker
    assert _issue_description_text({"changes": {"body": {"from": marker}}}) == marker
    assert _issue_description_text({"changes": {"body": {"to": marker}}}) == marker
    assert _issue_description_text({}) == ""


def test_issue_edit_ledger_provider_derived_from_repo_key(monkeypatch):
    from src.domains.runtime import issues_center as ic

    calls = []
    monkeypatch.setattr(
        "src.kernel.outbound_ledger.record_outbound",
        lambda *a, **k: calls.append((a, k)) or True,
    )
    ic._record_issue_edit("gitee:o/r", "o", "r", 7, "body", fallback_provider="gitcode")
    assert calls
    args, _kwargs = calls[0]
    assert args[0] == "gitee"
    assert args[1] == "gitee:o/r"


def test_gitee_multi_task_body_patch_hits_gitee_endpoint(monkeypatch):
    from src.domains.runtime import issues_center as ic

    calls = []
    monkeypatch.setattr(
        "src.kernel.outbound_ledger.record_outbound",
        lambda *a, **k: calls.append((a, k)) or True,
    )
    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.read.return_value = b'{"number": 7}'
    with patch("urllib.request.urlopen", return_value=fake_resp) as urlopen:
        ic._patch_gitee_issue_body(
            "tok", "o", "r", 7, "body\n---\n[multi-task-mode]", repo_key="gitee:o/r")
    req = urlopen.call_args.args[0]
    assert req.get_method() == "PATCH"
    assert req.full_url.startswith("https://gitee.com/api/v5/repos/o/issues/7?")
    body = json.loads(req.data.decode())
    assert body["body"] == "body\n---\n[multi-task-mode]"
    assert body["repo"] == "r"
    assert calls and calls[0][0][0] == "gitee"
