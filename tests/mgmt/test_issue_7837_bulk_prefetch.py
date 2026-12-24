"""Issue #7837：列表批量凭据读取的分块边界与预取命中/回退行为测试。"""
import sqlite3
from contextlib import contextmanager

import src.domains.insight.public as ip
import src.domains.mgmt.public as mp
from src.domains.mgmt.user import credential_health as ch


class _Cursor:
    def __init__(self, log, rows_fn):
        self.log = log
        self._rows_fn = rows_fn
        self._rows = []

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params or ())))
        self._rows = self._rows_fn(sql, tuple(params or ()))
        return self

    def fetchall(self):
        return self._rows

    def close(self):
        pass


@contextmanager
def _cursor_ctx(cursor):
    yield cursor


def _patch_cursor(module, monkeypatch, log, rows_fn):
    cur = _Cursor(log, rows_fn)
    monkeypatch.setattr(module, "_any_cursor", lambda write=False: _cursor_ctx(cur))
    return cur


def test_repo_credential_values_map_splits_at_bulk_in_limit(monkeypatch):
    log = []
    keys = [f"gitcode:o/r{i}" for i in range(501)]
    _patch_cursor(ip, monkeypatch, log,
                  lambda sql, params: [(k, f"v-{k}") for k in params[1:]])
    out = ip.repo_credential_values_map(keys + ["", keys[0]], "expires_at")
    assert len(out) == 501
    assert out[keys[0]] == f"v-{keys[0]}"
    assert [len(p) - 1 for _, p in log] == [500, 1]
    assert all(p[0] == "expires_at" for _, p in log)


def test_repo_credential_targets_map_splits_at_repo_key_chunk(monkeypatch):
    log = []
    keys = [f"gitcode:o/t{i}" for i in range(401)]
    _patch_cursor(mp, monkeypatch, log,
                  lambda sql, params: [(k, "7", "valid") for k in params])
    out = mp.repo_credential_targets_map(keys)
    assert len(out) == 401
    assert out[keys[0]] == ("7", "valid")
    assert [len(p) for _, p in log] == [400, 1]


def test_bulk_uses_prefetched_targets_and_expiry_maps(monkeypatch):
    keys = ["gitcode:o/a", "gitcode:o/b"]
    monkeypatch.setattr(mp, "repo_credential_targets_map",
                        lambda ks: {k: ("", "") for k in ks})
    monkeypatch.setattr(ip, "repo_credential_values_map",
                        lambda ks, cred_type: {keys[0]: "2099-01-01T00:00:00+00:00"})

    def _boom(*args, **kwargs):
        raise AssertionError("per-repo fallback must not run when prefetch succeeded")

    monkeypatch.setattr(ch, "_target", _boom)
    monkeypatch.setattr(ip, "repo_credential_value", _boom)

    out = ch.push_credential_health_bulk(keys)
    assert out[keys[0]]["push_credential_source"] == "repo_bot"
    assert out[keys[0]]["expires_at"] == "2099-01-01T00:00:00+00:00"
    assert out[keys[1]]["expires_at"] == ""


def test_bulk_falls_back_to_per_repo_reads_when_prefetch_fails(monkeypatch):
    rk = "gitcode:o/a"
    monkeypatch.setattr(mp, "repo_credential_targets_map",
                        lambda ks: (_ for _ in ()).throw(sqlite3.OperationalError("down")))
    monkeypatch.setattr(ip, "repo_credential_values_map",
                        lambda ks, cred_type: (_ for _ in ()).throw(
                            sqlite3.OperationalError("down")))
    monkeypatch.setattr(ch, "_target", lambda k: ("", ""))
    monkeypatch.setattr(ip, "repo_credential_value",
                        lambda k, cred_type: "2099-01-01T00:00:00+00:00")

    out = ch.push_credential_health_bulk([rk])
    assert out[rk]["push_credential_source"] == "repo_bot"
    assert out[rk]["expires_at"] == "2099-01-01T00:00:00+00:00"


def test_bulk_isolates_single_repo_failure(monkeypatch):
    keys = ["gitcode:o/ok", "gitcode:o/bad"]
    monkeypatch.setattr(mp, "repo_credential_targets_map", lambda ks: {})
    monkeypatch.setattr(ip, "repo_credential_values_map", lambda ks, cred_type: {})

    def _fake_push(rk, cache=None):
        if rk.endswith("/bad"):
            raise sqlite3.OperationalError("boom")
        return {"push_credential_health": "valid", "expires_at": "",
                "checked_at": "", "push_credential_source": "repo_bot"}

    monkeypatch.setattr(ch, "push_credential_health_for_repo", _fake_push)
    out = ch.push_credential_health_bulk(keys)
    assert out[keys[0]]["push_credential_health"] == "valid"
    assert out[keys[1]] == {"push_credential_health": "", "expires_at": "",
                            "checked_at": "", "push_credential_source": ""}


def test_host_credential_in_use_maps_host_uid_presence():
    assert ch._host_credential_in_use("") is False
    assert ch._host_credential_in_use("0") is False
    assert ch._host_credential_in_use("u-1") is True