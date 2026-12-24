"""Issue #6971：组织角色对账从 only-add 改为收敛与差异报告（REQ-02）。

覆盖 AC-01~06：重复/漂移绑定收敛、自定义与 repo scope 保留、幂等、
last-owner 保护、备份前置与恢复、回归。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "authz_reconcile.py"

_spec = importlib.util.spec_from_file_location("authz_reconcile_6971", SCRIPT)
assert _spec is not None and _spec.loader is not None
reconcile = importlib.util.module_from_spec(_spec)
sys.modules["authz_reconcile_6971"] = reconcile
_spec.loader.exec_module(reconcile)


@pytest.fixture
def authz(tmp_path, monkeypatch):
    from src.domains.authz import db, service

    monkeypatch.setenv("GRAPE_AUTHZ_DSN", str(tmp_path / "authz.sqlite"))
    db.reset()
    db.init()
    service.seed_min()
    try:
        yield service
    finally:
        db.reset()


def _facts(*, owner_id: str = "", members: list[dict] | None = None) -> dict:
    return {
        "accounts": [{"id": "u-1", "status": 1}],
        "orgs": [{"id": "o-1", "owner_id": owner_id, "is_personal": 0}],
        "members": members or [],
        "personal_repos": [],
    }


def _active(service, scope: str, ref: str) -> list[str]:
    return sorted(b["bundle_code"] for b in service.list_bindings(scope, ref)
                  if b.get("status") == "active")


def _run(monkeypatch, facts: dict, argv: list[str]) -> int:
    monkeypatch.setattr(reconcile, "_facts", lambda dsn: facts)
    monkeypatch.setattr(sys, "argv", ["authz_reconcile.py", *argv])
    return reconcile.main()


def _report(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _drift_fixture(service) -> None:
    service.upsert_subject("grape:u-1")
    service.grant("grape:u-1", "org-admin", "org:o-1")
    service.grant("grape:u-1", "org-member", "org:o-1")


def test_diff_reports_drift_and_apply_full_converges(authz, monkeypatch, tmp_path):
    service = authz
    _drift_fixture(service)
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])
    diff_path = tmp_path / "diff.json"
    backup = tmp_path / "backup.json"

    rc = _run(monkeypatch, facts, ["--diff", "--report-out", str(diff_path)])
    assert rc == 0
    diff = _report(diff_path)
    assert any(c["action"] == "remove" and c["bundle"] == "org-admin" for c in diff["changes"])
    assert _active(service, "org:o-1", "grape:u-1") == ["org-admin", "org-member"]

    rc = _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(backup)])
    assert rc == 0
    assert _active(service, "org:o-1", "grape:u-1") == ["org-member"]
    snapshot = _report(backup)
    assert {b["bundle"] for b in snapshot["bindings"]} >= {"org-admin", "org-member"}


def test_apply_full_preserves_custom_role_and_repo_scope(authz, monkeypatch, tmp_path):
    service = authz
    _drift_fixture(service)
    service.create_bundle("custom-auditor", selector={"actions": ["org.member.read"]})
    service.grant("grape:u-1", "custom-auditor", "org:o-1")
    service.grant("grape:u-1", "repo-viewer", "org:o-1/repo:R")
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])

    rc = _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(tmp_path / "b.json")])
    assert rc == 0
    assert "custom-auditor" in _active(service, "org:o-1", "grape:u-1")
    assert _active(service, "org:o-1/repo:R", "grape:u-1") == ["repo-viewer"]


def test_apply_full_is_idempotent(authz, monkeypatch, tmp_path):
    service = authz
    _drift_fixture(service)
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])

    assert _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(tmp_path / "b1.json")]) == 0
    assert _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(tmp_path / "b2.json")]) == 0
    diff_path = tmp_path / "diff.json"
    assert _run(monkeypatch, facts, ["--diff", "--report-out", str(diff_path)]) == 0
    assert _report(diff_path)["changes"] == []


def test_last_owner_is_protected(authz, monkeypatch, tmp_path):
    service = authz
    service.upsert_subject("grape:u-1")
    service.grant("grape:u-1", "org-owner", "org:o-1")
    facts = _facts(owner_id="", members=[])
    report_path = tmp_path / "report.json"

    rc = _run(monkeypatch, facts,
              ["--apply-full", "--backup-out", str(tmp_path / "b.json"), "--report-out", str(report_path)])
    assert rc == 10
    assert _active(service, "org:o-1", "grape:u-1") == ["org-owner"]
    assert any(p["reason"] == "LAST_OWNER_PROTECTED" for p in _report(report_path)["protected"])


def test_apply_full_requires_writable_backup_before_writes(authz, monkeypatch, tmp_path):
    service = authz
    _drift_fixture(service)
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])

    assert _run(monkeypatch, facts, ["--apply-full"]) == 20
    assert "org-admin" in _active(service, "org:o-1", "grape:u-1")

    unwritable = tmp_path / "missing" / "backup.json"
    assert _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(unwritable)]) == 20
    assert "org-admin" in _active(service, "org:o-1", "grape:u-1")


def test_restore_from_backup_returns_to_empty_diff(authz, monkeypatch, tmp_path):
    service = authz
    service.upsert_subject("grape:u-1")
    service.grant("grape:u-1", "org-member", "org:o-1")
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])
    backup = tmp_path / "backup.json"

    assert _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(backup)]) == 0
    service.revoke("grape:u-1", "org-member", "org:o-1")
    assert _active(service, "org:o-1", "grape:u-1") == []

    assert _run(monkeypatch, facts, ["--restore-from", str(backup)]) == 0
    diff_path = tmp_path / "diff.json"
    assert _run(monkeypatch, facts, ["--diff", "--report-out", str(diff_path)]) == 0
    assert _report(diff_path)["changes"] == []


def test_missing_dsn_exits_config(authz, monkeypatch):
    monkeypatch.delenv("GRAPE_AUTHZ_DSN", raising=False)
    monkeypatch.setattr(reconcile, "_dsn", lambda: "")
    monkeypatch.setattr(sys, "argv", ["authz_reconcile.py", "--diff"])
    assert reconcile.main() == 2

def test_apply_full_records_system_operator_for_revoke(authz, monkeypatch, tmp_path):
    service = authz
    _drift_fixture(service)
    from src.domains.mgmt.audit import bridge

    class _Writer:
        def __init__(self):
            self.events = []

        def write(self, event):
            self.events.append(event)

    writer = _Writer()
    monkeypatch.setenv("GRAPE_AUDIT_ENABLED", "1")
    monkeypatch.setattr(bridge, "_STORE", writer)
    facts = _facts(members=[{"org_id": "o-1", "user_id": "u-1", "role": "member"}])

    assert _run(monkeypatch, facts,
                ["--apply-full", "--backup-out", str(tmp_path / "b.json")]) == 0

    revokes = [e for e in writer.events if e.event_type == "authz_revoke"]
    assert revokes
    for event in revokes:
        assert event.actor.id == "system"
        assert event.actor.type == "system"
        assert event.detail["operator_id"] == "system"
        assert event.detail["operator_type"] == "system"
        assert event.detail["operator_source"] == "system:authz_reconcile"


def test_personal_org_owner_converges_to_personal_owner(authz, monkeypatch, tmp_path):
    service = authz
    facts = {
        "accounts": [{"id": "u-1", "status": 1}],
        "orgs": [{"id": "o-p", "owner_id": "u-1", "is_personal": 1}],
        "members": [],
        "personal_repos": [],
    }
    rc = _run(monkeypatch, facts, ["--apply-full", "--backup-out", str(tmp_path / "b.json")])
    assert rc == 0
    assert _active(service, "org:o-p", "grape:u-1") == ["personal-owner"]
    diff_path = tmp_path / "d.json"
    assert _run(monkeypatch, facts, ["--diff", "--report-out", str(diff_path)]) == 0
    assert _report(diff_path)["changes"] == []
