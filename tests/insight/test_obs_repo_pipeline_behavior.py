from datetime import datetime, timedelta, timezone

from src.domains.insight.observability import repo_pipeline as rp


NOW = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.isoformat()


class FakeVcsClient:
    pr_calls = 0
    issue_calls = 0

    def __init__(self, provider, token, owner, repo):
        pass

    def list_prs(self, state="all", page=0, per_page=100, timeout=None):
        FakeVcsClient.pr_calls += 1
        if page != 1:
            return []
        return [
            {"number": 201, "state": "open", "head": {"ref": "feat/issue-12"}},
            {"number": 202, "state": "merged", "merged_at": _iso(NOW),
             "head": {"ref": "feat/issue-11"}},
            {"number": 203, "state": "closed", "closed_at": _iso(NOW),
             "head": {"ref": "feat/issue-13"}},
        ]

    def list_issues(self, state="all", page=0, per_page=100, timeout=None):
        FakeVcsClient.issue_calls += 1
        if page != 1:
            return []
        return [
            {"number": 10, "state": "open",
             "created_at": _iso(NOW - timedelta(days=90))},
            {"number": 11, "state": "closed",
             "created_at": _iso(NOW - timedelta(days=1)), "closed_at": _iso(NOW)},
            {"number": 12, "state": "open",
             "created_at": _iso(NOW - timedelta(days=1))},
            {"number": 13, "state": "open",
             "created_at": _iso(NOW - timedelta(days=1))},
            {"number": 14, "state": "open",
             "created_at": _iso(NOW - timedelta(days=40))},
        ]


def _window(now=NOW):
    start, end = rp._day_window(now)
    return rp._Window(start=start, end=end, now=now)


def _platform_map():
    out = {}
    for num, days in ((10, 90), (11, 1), (12, 1), (13, 1), (14, 40)):
        out[num] = {"number": num, "scene_id": "s",
                    "created_at": NOW - timedelta(days=days)}
    return out


def _patch_collect(monkeypatch, delivery, non_delivery):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public
    import src.kernel.repo_key as repo_key_mod

    FakeVcsClient.pr_calls = 0
    FakeVcsClient.issue_calls = 0
    monkeypatch.setattr(mgmt_public, "repo_token_for", lambda repo_key: "tok")
    monkeypatch.setattr(rt_public, "VcsApiClient", FakeVcsClient)
    monkeypatch.setattr(repo_key_mod, "parse_repo_key",
                        lambda repo_key: ("gitcode", "o", "r"))
    monkeypatch.setattr(rp, "_load_scenes",
                        lambda repo_key: ((delivery, non_delivery, []), None))
    monkeypatch.setattr(rp, "_load_review_table",
                        lambda *a, **k: (rp._empty_table(), None))
    monkeypatch.setattr(rp, "_platform_issue_map", lambda repo_key: _platform_map())
    monkeypatch.setattr(rp, "_handoff_map", lambda *a, **k: ({}, False))
    return rp._collect_refresh_data("gitcode:o/r", _window(), None)


def test_collect_keeps_legacy_window_metrics_and_adds_all_time_metrics(monkeypatch):
    delivery = [{"id": "s", "name": "Delivery", "nodes": [{"id": "coding"}]}]
    data = _patch_collect(monkeypatch, delivery, [])
    total = data["delivery_table"]["total"]
    assert total["monthly_total"] == 3
    assert total["monthly_closed"] == 1
    assert total["monthly_garbage"] == 1
    assert total["close_rate"] == 0.5
    assert total["garbage_rate"] == 1 / 3
    assert total["all_time_total"] == 5
    assert total["all_time_closed"] == 1
    assert total["all_time_garbage"] == 1
    assert total["all_time_close_rate"] == 0.25
    assert total["all_time_garbage_rate"] == 0.2
    assert total["open_issues"] == 4
    assert total["open_ge2d"] == 2
    assert total["open_ge7d"] == 2
    assert total["in_flight_pr"] == 1
    assert total["today_closed"] == 1
    thresholds = rp._thresholds()
    assert thresholds == {
        "open_ge2d_days": 2,
        "open_ge7d_days": 7,
        "monthly_window_days": 30,
    }
    assert FakeVcsClient.pr_calls == 1
    assert FakeVcsClient.issue_calls == 1


def test_collect_skips_pr_list_without_delivery_scenes(monkeypatch):
    non_delivery = [{"id": "s", "name": "Analysis", "nodes": [{"id": "issue"}]}]
    _patch_collect(monkeypatch, [], non_delivery)
    assert FakeVcsClient.pr_calls == 0
    assert FakeVcsClient.issue_calls == 1


def _patch_response(monkeypatch, updated_ago_seconds):
    now = datetime.now(timezone.utc)
    row = {
        "repo_key": "gitcode:o/r",
        "snapshot_json": "{}",
        "snapshot_at": _iso(now - timedelta(seconds=updated_ago_seconds)),
        "last_success_at": _iso(now - timedelta(seconds=updated_ago_seconds)),
        "last_access_at": _iso(now),
        "vcs_ok": 1,
        "vcs_error": "",
        "vcs_failed_at": "",
        "schema_version": 1,
        "updated_at": _iso(now - timedelta(seconds=updated_ago_seconds)),
    }
    calls = []
    monkeypatch.setattr(rp, "_get_row", lambda repo_key: row)
    monkeypatch.setattr(rp, "trigger_refresh", lambda repo_key: calls.append(repo_key) or True)
    monkeypatch.setattr(rp, "is_refreshing", lambda repo_key: False)
    monkeypatch.setattr(rp, "_touch_access", lambda *a, **k: None)
    return calls


def test_response_force_respects_manual_cooldown(monkeypatch):
    calls = _patch_response(monkeypatch, updated_ago_seconds=300)
    data = rp.response_for_repo("gitcode:o/r", force=True)
    assert calls == []
    assert data["refreshing"] is False

    calls = _patch_response(monkeypatch, updated_ago_seconds=660)
    data = rp.response_for_repo("gitcode:o/r", force=True)
    assert calls == ["gitcode:o/r"]
    assert data["refreshing"] is True


def test_response_access_refresh_respects_access_trigger(monkeypatch):
    calls = _patch_response(monkeypatch, updated_ago_seconds=600)
    data = rp.response_for_repo("gitcode:o/r", force=False)
    assert calls == []
    assert data["refreshing"] is False

    calls = _patch_response(monkeypatch, updated_ago_seconds=1860)
    data = rp.response_for_repo("gitcode:o/r", force=False)
    assert calls == ["gitcode:o/r"]
    assert data["refreshing"] is True
