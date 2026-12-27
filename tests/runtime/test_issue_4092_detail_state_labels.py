import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

REPO = "gitcode:own/repo4092"
_STATE_LABELS = {"provider": "gitcode",
                 "issue": {"id": 991, "number": 4092, "title": "t",
                           "state": "opened",
                           "labels": [{"name": "bug"}, {"name": "P1"}]}}


def _patch_aggregate(monkeypatch, ri, number: str = "4092"):
    import src.domains.runtime.pipeline_status as ps

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {number: {"stage": "coding"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {number: []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_pipeline_from_archive", lambda ks, n: None)
    monkeypatch.setattr(ri, "_pipeline_from_events",
                        lambda rk, n, evs: {"issue": {}, "summary": "",
                                            "status": "unknown", "segments": []})
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("", ""))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])


class TestDetailStateLabels4092:
    def test_aggregate_path_exposes_state_and_labels(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup",
                            lambda o, r, n, u: dict(_STATE_LABELS))
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["state"] == "opened"
        assert out["labels"] == [{"name": "bug"}, {"name": "P1"}]
        assert out["stage"] == "coding" and out["number"] == 4092

    def test_aggregate_path_exposes_priority_and_issue_type(self, monkeypatch):
        """Issue #7088：detail 顶层透出 VCS 回读的 priority/issue_type。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: {
            "provider": "gitcode",
            "issue": {"id": 991, "number": 4092, "state": "opened", "labels": [],
                      "priority": 3, "issue_type": "Task-任务"},
        })
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["priority"] == 3
        assert out["issue_type"] == "Task-任务"

    def test_vcs_fallback_path_exposes_labels_too(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {})
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: dict(_STATE_LABELS))
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["source"] == "vcs"
        assert out["state"] == "opened"
        assert [l["name"] for l in out["labels"]] == ["bug", "P1"]

    def test_upstream_unavailable_degrades_to_empty_but_keeps_keys(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: None)
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["state"] == ""
        assert out["labels"] == []

    def test_vcs_fallback_state_none_normalizes_to_empty(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {})
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_vcs_issue_lookup",
                            lambda o, r, n, u: {"provider": "gitcode",
                                                "issue": {"id": 1, "state": None, "labels": None}})
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["source"] == "vcs"
        assert out["state"] == ""
        assert out["labels"] == []

    def test_hash_prefix_number_is_normalized_before_lookup(self, monkeypatch):
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        seen: list[str] = []

        def fake_lookup(o, r, n, u):
            seen.append(n)
            return dict(_STATE_LABELS)

        monkeypatch.setattr(ri, "_vcs_issue_lookup", fake_lookup)
        out = ri.get_issue_detail("own", "repo4092", "#4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert seen == ["4092"]
        assert out["state"] == "opened"
        assert [l["name"] for l in out["labels"]] == ["bug", "P1"]