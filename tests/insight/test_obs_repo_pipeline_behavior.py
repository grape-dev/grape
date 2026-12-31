from datetime import datetime, timedelta, timezone

from src.domains.insight.observability import repo_pipeline as rp


def _now():
    return datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def _window(now):
    start, end = rp._day_window(now)
    return rp._Window(start=start, end=end, now=now)


def _issue(num, created_days_ago, state="open"):
    now = _now()
    return {
        "number": num,
        "state": state,
        "created_at": now - timedelta(days=created_days_ago),
        "closed_at": now if state == "closed" else None,
    }


def test_all_time_cohort_counts_issues_older_than_thirty_days():
    now = _now()
    old, new = 10, 11
    ctx = rp._IssuePoolInputs(
        platform_map={
            old: {"number": old, "created_at": now - timedelta(days=90), "scene_id": "s"},
            new: {"number": new, "created_at": now - timedelta(days=1), "scene_id": "s"},
        },
        vcs_issue_map={old: _issue(old, 90), new: _issue(new, 1)},
        prs_by_issue={},
        batch_keys=set(),
        window=_window(now),
        open_age_ge2_days=2,
        open_age_ge7_days=7,
        monthly_window_days=30,
        monthly_future_skew_days=1,
    )
    flags = rp._IssueFlags()
    rp._issue_flags_for_pool({old, new}, ctx, flags, record_pr=True, record_monthly=True)
    metrics = rp._flags_to_metrics(flags)
    assert flags.cohort == {new}
    assert flags.all_time_cohort == {old, new}
    assert metrics["monthly_total"] == 1
    assert metrics["all_time_total"] == 2
    assert metrics["open_ge7d"] == 1


def test_manual_refresh_cooldown_defaults_to_ten_minutes():
    now = _now()
    assert rp.force_min_interval_sec() == 600
    fresh = {"updated_at": (now - timedelta(minutes=5)).isoformat()}
    stale = {"updated_at": (now - timedelta(minutes=11)).isoformat()}
    assert not rp._due_for_refresh(fresh, now, rp.force_min_interval_sec())
    assert rp._due_for_refresh(stale, now, rp.force_min_interval_sec())


def _patch_collect(monkeypatch, scenes):
    seen = []

    monkeypatch.setattr(rp, "_load_scenes", lambda repo_key: (scenes, None))
    monkeypatch.setattr(rp, "_load_review_table", lambda *a, **k: (rp._empty_table(), None))
    monkeypatch.setattr(rp, "_load_issue_tables", lambda *a, **k: (
        (rp._empty_table(), rp._empty_table()), None, False))

    def fake_vcs(repo_key, need_prs=True):
        seen.append(need_prs)
        return (([], [], False), None)

    monkeypatch.setattr(rp, "_load_vcs_tables", fake_vcs)
    rp._collect_refresh_data("gitcode:o/r", _window(_now()), None)
    return seen


def test_collect_skips_pr_fetch_without_delivery_scenes(monkeypatch):
    scenes = ([], [{"id": "s", "name": "s"}], [])
    assert _patch_collect(monkeypatch, scenes) == [False]


def test_collect_keeps_pr_fetch_with_delivery_scenes(monkeypatch):
    scenes = ([{"id": "d", "name": "d"}], [], [])
    assert _patch_collect(monkeypatch, scenes) == [True]