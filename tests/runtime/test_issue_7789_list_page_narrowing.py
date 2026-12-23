"""Issue #7789: paged issues_list narrows aggregation to the returned page.

Covers the three behaviors that keep repo-level list queries from scanning the
whole repository on large repos:
1. attachment batch reads only enumerate the page's issue-number prefixes;
2. paged list fetches PR subscription cards in light mode for merge/sort, then
   hydrates only PR numbers that land on the page;
3. fields=basic returns the check-dup projection without event/stage/attachment
   enrichment or PR heavy hydration.
"""
from __future__ import annotations

import pytest


REPO = "gitcode:own/repo7789"
ISSUE_NUMBERS = ["1", "2", "3"]


class _RecordingObs:
    def __init__(self, keys):
        self.keys = keys
        self.prefixes = []

    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        self.prefixes.append(prefix)
        return [{"key": k, "size": 5} for k in self.keys if k.startswith(prefix)], None

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}?Expires={expires}"


def test_attachment_batch_with_numbers_queries_only_page_prefixes(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys = [f"issue_attachments/own/repo7789/{n}/f.md" for n in ISSUE_NUMBERS]
    fake = _RecordingObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    batch = ri._issue_attachments_batch_uncached([REPO], numbers=["2"])

    assert list(batch) == ["2"]
    assert len(fake.prefixes) == 1
    assert fake.prefixes[0].endswith("/2/")


def test_paged_list_narrows_attachments_events_and_pr_hydration(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    items = [
        {"id": 1, "repo_key": REPO, "issue_number": 1, "number": 1,
         "title": "issue-1", "status": "active", "created_at": "2026-01-05 00:00:00"},
        {"id": 2, "repo_key": REPO, "issue_number": 2, "number": 2,
         "title": "issue-2", "status": "active", "created_at": "2026-01-02 00:00:00"},
    ]
    light_cards = [
        {"id": -10, "issue_number": 10, "number": 10, "title": "PR 10", "status": "completed",
         "created_at": "2026-01-04 00:00:00", "state": "closed", "is_pr_event": True},
        {"id": -11, "issue_number": 11, "number": 11, "title": "PR 11", "status": "completed",
         "created_at": "2026-01-01 00:00:00", "state": "closed", "is_pr_event": True},
    ]
    full_page_card = dict(light_cards[0], qa_history=[{"seq": 99}], hydrated=True)
    calls = {"attach": [], "events": [], "stage": [], "pr": []}

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: list(items))
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": len(items))
    monkeypatch.setattr(ri, "_group_events_by_issue",
                        lambda ks, numbers=None: calls["events"].append(list(numbers or [])) or {})
    monkeypatch.setattr(ri, "_issue_stage_map",
                        lambda ks, numbers=None, include_detail=False: calls["stage"].append(list(numbers or [])) or {})
    monkeypatch.setattr(ri, "_issue_attachments_batch",
                        lambda ks, numbers=None: calls["attach"].append(numbers) or {})
    monkeypatch.setattr(ri, "_repo_scene_options", lambda o, r, q="": [])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    def _pr(ks, cache=False, light=False, pr_numbers=None):
        calls["pr"].append({"light": light, "pr_numbers": pr_numbers})
        if light:
            return [dict(c) for c in light_cards]
        return [dict(full_page_card)] if pr_numbers == [10] else []

    monkeypatch.setattr(ri, "_query_pr_subscription_events", _pr)

    out = ri.list_repo_issues(
        "own", "repo7789", status="", sort_order="desc", mode="time",
        assignees="", creators="", q="", statuses="", scene_id="",
        page=1, per_page=2, recent_terminal=None, include_deleted=0,
        include_synthetic=0, fields="full", user={"id": 1, "org_id": 0})

    assert calls["attach"] == [["1"]]
    assert calls["events"] == [["1"]]
    assert calls["stage"] == [["1"]]
    assert calls["pr"] == [
        {"light": True, "pr_numbers": None},
        {"light": False, "pr_numbers": [10]},
    ]
    assert [it.get("number") for it in out["issues"]] == [1, 10]
    pr_rows = [it for it in out["issues"] if it.get("is_pr_event")]
    assert pr_rows and pr_rows[0].get("hydrated") is True
    assert pr_rows[0]["qa_history"] == [{"seq": 99}]


def test_basic_fields_projection_skips_heavy_enrichment(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    items = [{"id": 1, "repo_key": REPO, "issue_number": 7, "number": 7,
              "title": "dup-check", "state": "open", "status": "active",
              "created_at": "2026-01-05 00:00:00"}]
    pr_calls = []

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: list(items))
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": 1)
    monkeypatch.setattr(ri, "_repo_scene_options", lambda o, r, q="": [])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    def _heavy(*a, **k):
        raise AssertionError("fields=basic must not run heavy list enrichment")

    monkeypatch.setattr(ri, "_group_events_by_issue", _heavy)
    monkeypatch.setattr(ri, "_issue_stage_map", _heavy)
    monkeypatch.setattr(ri, "_issue_attachments_batch", _heavy)

    def _pr(ks, cache=False, light=False, pr_numbers=None):
        pr_calls.append({"light": light, "pr_numbers": pr_numbers})
        return [{"id": -8, "issue_number": 8, "number": 8, "title": "PR 8",
                 "state": "closed", "status": "completed",
                 "created_at": "2026-01-04 00:00:00", "is_pr_event": True}]

    monkeypatch.setattr(ri, "_query_pr_subscription_events", _pr)

    out = ri.list_repo_issues(
        "own", "repo7789", status="", sort_order="desc", mode="time",
        assignees="", creators="", q="", statuses="", scene_id="",
        page=1, per_page=50, recent_terminal=None, include_deleted=0,
        include_synthetic=0, fields="basic", user={"id": 1, "org_id": 0})

    assert pr_calls == [{"light": True, "pr_numbers": None}]
    assert out["issues"] == [
        {"number": 7, "title": "dup-check", "state": "open", "status": "active", "labels": []},
        {"number": 8, "title": "PR 8", "state": "closed", "status": "completed", "labels": []},
    ]
