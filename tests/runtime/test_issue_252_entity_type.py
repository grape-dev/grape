import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/issue252-test"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()



class TestExtractEntityType:
    def test_issue_url(self):
        from src.domains.runtime.event_store import _extract_entity_type_from_text
        assert _extract_entity_type_from_text("see https://gitcode.com/owner/repo/issues/224") == "issue"

    def test_pull_url(self):
        from src.domains.runtime.event_store import _extract_entity_type_from_text
        assert _extract_entity_type_from_text("see https://gitcode.com/owner/repo/pulls/224") == "pull_request"

    def test_merge_request_url(self):
        from src.domains.runtime.event_store import _extract_entity_type_from_text
        assert _extract_entity_type_from_text("see /merge_requests/224") == "pull_request"

    def test_hash_only_no_type(self):
        from src.domains.runtime.event_store import _extract_entity_type_from_text
        assert _extract_entity_type_from_text("fixes #224") == ""

    def test_empty(self):
        from src.domains.runtime.event_store import _extract_entity_type_from_text
        assert _extract_entity_type_from_text("") == ""



class TestResolvePrIssueIdSelfRef:
    def test_pr_title_with_issue_url_resolves(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 224,
                "title": "fix: 修复 /issues/224 的问题",
                "source_branch": "feat/fix",
            },
        }
        result = resolve_pr_issue_id(payload)
        assert result == "#224"

    def test_pr_title_with_pull_url_self_ref_skipped(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 224,
                "title": "PR /pulls/224 描述",
                "source_branch": "feat/fix",
            },
        }
        result = resolve_pr_issue_id(payload)
        assert result == ""

    def test_pr_title_hash_self_number_not_linked(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 224,
                "title": "fixes #224",
                "source_branch": "feat/fix",
            },
        }
        result = resolve_pr_issue_id(payload)
        assert result == ""

    def test_pr_title_with_pull_url_different_num_not_issue_link(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 224,
                "title": "rebase from /pulls/300",
                "source_branch": "feat/fix",
            },
        }
        result = resolve_pr_issue_id(payload)
        assert result == ""

    def test_pr_with_linked_issues_list_not_evidence(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 224,
                "title": "some title",
                "source_branch": "feat/fix",
            },
            "issues": [{"number": 1762}],
        }
        result = resolve_pr_issue_id(payload)
        assert result == ""

    def test_pr_branch_issue_n(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {
                "iid": 300,
                "title": "",
                "source_branch": "issue-224",
            },
        }
        result = resolve_pr_issue_id(payload)
        assert result == "#224"



class TestNumFromIssueId:
    def test_normal_issue_id(self):
        from src.domains.runtime.routes.issues import _num_from_issue_id
        assert _num_from_issue_id("#224") == "224"

    def test_pr_subscription_id_excluded(self):
        from src.domains.runtime.routes.issues import _num_from_issue_id
        assert _num_from_issue_id("#pr_224_scene123") == ""

    def test_pr_subscription_id_no_scene(self):
        from src.domains.runtime.routes.issues import _num_from_issue_id
        assert _num_from_issue_id("#pr_224") == ""

    def test_empty(self):
        from src.domains.runtime.routes.issues import _num_from_issue_id
        assert _num_from_issue_id("") == ""

    def test_zero(self):
        from src.domains.runtime.routes.issues import _num_from_issue_id
        assert _num_from_issue_id("#0") == "0"



class TestGroupEventsByEntityType:
    def test_pr_events_excluded_from_issue_group(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.routes.issues import _group_events_by_issue, _issue_group_events

        append_event(repo_key=REPO, event_type="issue_opened", title="Issue #224",
                     issue_id="#224", agent_type="vod", entity_type="issue")
        append_event(repo_key=REPO, event_type="pull_request_opened", title="PR #224",
                     issue_id="#224", agent_type="coding", entity_type="pull_request")

        groups = _group_events_by_issue([REPO])
        events_224 = _issue_group_events(groups, [REPO], "224")
        assert len(events_224) == 1, f"expected 1 issue event, got {len(events_224)}"
        assert events_224[0]["event_type"] == "issue_opened"

    def test_old_events_without_entity_type_included(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.routes.issues import _group_events_by_issue, _issue_group_events

        append_event(repo_key=REPO, event_type="issue_opened", title="Old Issue #224",
                     issue_id="#224", agent_type="vod")

        groups = _group_events_by_issue([REPO])
        events_224 = _issue_group_events(groups, [REPO], "224")
        assert len(events_224) == 1
        assert events_224[0]["event_type"] == "issue_opened"

    def test_pr_subscription_events_excluded(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.routes.issues import _group_events_by_issue, _issue_group_events

        append_event(repo_key=REPO, event_type="issue_opened", title="Issue #224",
                     issue_id="#224", agent_type="vod", entity_type="issue")
        append_event(repo_key=REPO, event_type="a2a_event", title="PR sub QA",
                     issue_id="#pr_224_scene1", agent_type="qa", entity_type="pull_request",
                     scene_id="scene1")

        groups = _group_events_by_issue([REPO])
        events_224 = _issue_group_events(groups, [REPO], "224")
        assert len(events_224) == 1, f"PR subscription event should not be in issue group, got {len(events_224)}"



class TestAppendEventEntityType:
    def test_entity_type_stored(self):
        from src.domains.runtime.event_store import append_event
        seq = append_event(repo_key=REPO, event_type="pull_request_opened",
                           title="PR #224", issue_id="#224", agent_type="coding",
                           entity_type="pull_request")
        assert seq > 0
        with db_lock:
            c = db.cursor()
            c.execute("SELECT entity_type FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
        assert row is not None
        assert row[0] == "pull_request"

    def test_entity_type_default_empty(self):
        from src.domains.runtime.event_store import append_event
        seq = append_event(repo_key=REPO, event_type="issue_opened",
                           title="Issue #224", issue_id="#224", agent_type="vod")
        assert seq > 0
        with db_lock:
            c = db.cursor()
            c.execute("SELECT entity_type FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
        assert row is not None
        assert row[0] == ""



class TestSameNumberE2E:
    def test_issue_and_pr_same_number_separated(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.routes.issues import _group_events_by_issue, _issue_group_events, _query_pr_subscription_events

        append_event(repo_key=REPO, event_type="issue_opened", title="Issue #224",
                     issue_id="#224", agent_type="vod", entity_type="issue")
        append_event(repo_key=REPO, event_type="issue_comment", title="Comment on #224",
                     issue_id="#224", agent_type="issue", entity_type="issue")
        append_event(repo_key=REPO, event_type="pull_request_opened", title="PR #224",
                     issue_id="#224", agent_type="coding", entity_type="pull_request")

        groups = _group_events_by_issue([REPO])
        events_224 = _issue_group_events(groups, [REPO], "224")

        assert len(events_224) == 2
        for ev in events_224:
            assert ev["event_type"] in ("issue_opened", "issue_comment")
