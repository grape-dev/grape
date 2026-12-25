"""transfer_owner_atomic keeps owner_id and member roles consistent."""

from __future__ import annotations

import pytest


class _Cursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = 0
        self._row = None

    def execute(self, sql, params=()):
        st = self.state
        s = " ".join(sql.split())
        if s.startswith("SELECT role FROM org_member"):
            org_id, user_id = params
            role = st["members"].get((org_id, user_id))
            self._row = (role,) if role is not None else None
        elif s.startswith("UPDATE org_member SET role='owner'"):
            org_id, user_id = params
            if (org_id, user_id) not in st["members"]:
                self.rowcount = 0
            else:
                st["members"][(org_id, user_id)] = "owner"
                self.rowcount = 1
        elif s.startswith("UPDATE org_member SET role='admin'"):
            org_id, user_id = params
            st["members"][(org_id, user_id)] = "admin"
            self.rowcount = 1
        elif s.startswith("UPDATE organization SET owner_id"):
            owner_id, org_id = params
            if org_id not in st["orgs"]:
                self.rowcount = 0
            else:
                st["orgs"][org_id] = owner_id
                self.rowcount = 1
        else:
            raise AssertionError(sql)
        return self

    def fetchone(self):
        return self._row


class _DB:
    def __init__(self, state):
        self.state = state
        self.committed = 0
        self.rolled_back = 0

    def cursor(self):
        return _Cursor(self.state)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1


def _run(monkeypatch, state, current="u1", target="u2"):
    from src.domains.mgmt.user import org_db

    fake = _DB(state)
    monkeypatch.setattr(org_db, "db", fake)
    monkeypatch.setattr(org_db, "_authz_sync", lambda: None)
    return org_db.transfer_owner_atomic("o1", current, target), fake


def test_transfer_owner_atomic_success(monkeypatch):
    state = {"orgs": {"o1": "u1"}, "members": {("o1", "u1"): "owner", ("o1", "u2"): "admin"}}
    result, fake = _run(monkeypatch, state)
    assert result == "ok"
    assert state["orgs"]["o1"] == "u2"
    assert state["members"][("o1", "u1")] == "admin"
    assert state["members"][("o1", "u2")] == "owner"
    assert fake.committed == 1 and fake.rolled_back == 0


def test_transfer_owner_atomic_rejections(monkeypatch):
    state = {"orgs": {"o1": "u1"}, "members": {("o1", "u1"): "owner", ("o1", "u2"): "member"}}
    assert _run(monkeypatch, state, current="u9", target="u2")[0] == "not_owner"
    assert _run(monkeypatch, state, current="u1", target="u9")[0] == "target_not_member"
    state["members"][("o1", "u2")] = "owner"
    assert _run(monkeypatch, state)[0] == "target_is_owner"


def test_transfer_owner_atomic_rolls_back_when_org_missing(monkeypatch):
    state = {"orgs": {}, "members": {("o1", "u1"): "owner", ("o1", "u2"): "admin"}}
    with pytest.raises(RuntimeError, match="ORGANIZATION_NOT_FOUND"):
        _run(monkeypatch, state)
