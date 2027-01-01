from __future__ import annotations

import sqlite3

import pytest

from src.domains.runtime import issue_query


def _raise_on_legacy(_name, _params):
    if _name == "issue_state_legacy_row":
        raise sqlite3.OperationalError("no such table: issue_state")
    return None


@pytest.fixture()
def no_card(monkeypatch):
    import src.kernel.gsb.provider as gsb_provider

    class _Svc:
        def get_issue_card(self, _repo_key, _num):
            return None

    monkeypatch.setattr(gsb_provider, "get_service", lambda _name: _Svc())
    return monkeypatch


def test_stage_read_tolerates_dropped_legacy_table(no_card):
    no_card.setattr(issue_query.rt, "read_one_any", _raise_on_legacy)

    stage, read_failed = issue_query._get_issue_stage_impl("gitlab:acme/demo", 7)

    assert stage is None
    assert read_failed is False


def test_stage_read_does_not_swallow_other_db_errors(no_card):
    def _boom(_name, _params):
        if _name == "issue_state_legacy_row":
            raise sqlite3.OperationalError("database is locked")
        return None

    no_card.setattr(issue_query.rt, "read_one_any", _boom)

    stage, _read_failed = issue_query._get_issue_stage_impl("gitlab:acme/demo", 8)

    assert stage is None


def test_get_issue_stage_keeps_returning_none(no_card):
    no_card.setattr(issue_query.rt, "read_one_any", _raise_on_legacy)

    assert issue_query.get_issue_stage("gitlab:acme/demo", 9) is None


def test_card_row_short_circuits_legacy_read(monkeypatch):
    calls = []

    def _read(name, _params):
        calls.append(name)
        if name == "issue_card_row":
            return ("issue", "vod", "alice", "1", "2027-01-01", "", "", 0, "", 0, 0)
        return None

    monkeypatch.setattr(issue_query.rt, "read_one_any", _read)

    stage, read_failed = issue_query._get_issue_stage_impl("gitlab:acme/demo", 10)

    assert stage["stage"] == "issue"
    assert read_failed is False
    assert "issue_state_legacy_row" not in calls
