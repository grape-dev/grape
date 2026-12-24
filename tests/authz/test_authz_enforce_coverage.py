"""全量 enforce 覆盖清单：路由展开、白名单摘要、拒绝路径与 shadow 落库。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, FastAPI

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "authz_enforce_coverage.py"


def test_build_registry_expands_included_router(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
    from src.api.authz_global import build_registry

    router = APIRouter()

    @router.get("/orgs/{org_id}/members")
    def _members(org_id: str):
        return {"org_id": org_id}

    app = FastAPI()
    app.include_router(router, prefix="/api")

    capabilities = {e.capability for e in build_registry(app)}
    assert "org.member.read" in capabilities


def test_startup_summary_reports_shadow_reason(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "shadow")
    allowlist = tmp_path / "allowlist.json"
    allowlist.write_text(json.dumps({"modules": [
        {"module": "org.member", "reason": "先 shadow 观察", "review_on": "2027-03-31"}
    ]}), encoding="utf-8")
    monkeypatch.setenv("GRAPE_AUTHZ_SHADOW_ALLOWLIST", str(allowlist))
    from src.api.authz_global import _log_coverage_summary, build_registry

    router = APIRouter()

    @router.get("/orgs/{org_id}/members")
    def _members(org_id: str):
        return {"org_id": org_id}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    with caplog.at_level("INFO"):
        _log_coverage_summary(build_registry(app))
    assert "module=org.member" in caplog.text
    assert "先 shadow 观察" in caplog.text
    assert "2027-03-31" in caplog.text


def test_allowlist_corrupt_degrades(monkeypatch, tmp_path, caplog):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("GRAPE_AUTHZ_SHADOW_ALLOWLIST", str(bad))
    from src.api.authz_global import load_shadow_allowlist

    with caplog.at_level("WARNING"):
        assert load_shadow_allowlist() == {}
    assert "unreadable" in caplog.text


def test_allowlist_flat_string_value_degrades(monkeypatch, tmp_path, caplog):
    """扁平映射的值不是映射时按理由兜底并降级，装配不得因 TypeError 中断。"""
    flat = tmp_path / "flat.json"
    flat.write_text(json.dumps({"org.member": "先 shadow 观察"}), encoding="utf-8")
    monkeypatch.setenv("GRAPE_AUTHZ_SHADOW_ALLOWLIST", str(flat))
    from src.api.authz_global import load_shadow_allowlist

    with caplog.at_level("WARNING"):
        assert load_shadow_allowlist() == {}
    assert "bad entry module=org.member" in caplog.text


def test_shadow_deny_writes_decision_log(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
    from src.api import authz_pep
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    try:
        service.upsert_subject("grape:9", "human")
        ok, res = authz_pep.authorize(
            subject="grape:9", capability="repo.code.read",
            scope="org:acme/repo:A",
        )
        assert ok is True
        assert res["mode"] == "shadow"
        row = db.conn().execute(
            "SELECT allow, reason FROM grape_t_auth_decision_log"
            " WHERE capability=? ORDER BY ts DESC LIMIT 1", ("repo.code.read",)
        ).fetchone()
        assert row is not None
        assert row[0] == 0
    finally:
        db.reset()


def test_enforce_modules_deny_org_member_write(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setenv("GRAPE_AUTHZ_ENFORCE_MODULES", "org.member,org.role")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
    from fastapi.testclient import TestClient

    from src.api import authz_config
    from src.api.deps import get_current_user_or_api_key
    from src.domains.authz import db, membership_sync, service

    db.reset()
    db.init()
    service.seed_min()
    membership_sync.sync_owner("org-1", "u1")
    membership_sync.sync_member("org-1", "u2", "member")

    holder = {"user": {"id": "u1", "auth_type": "jwt"}}
    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: holder["user"]
    try:
        with TestClient(app) as client:
            owner = client.get("/api/authz/roles", params={"org_id": "org-1"})
            assert owner.status_code == 200

            holder["user"] = {"id": "u2", "auth_type": "jwt"}
            member = client.put("/api/authz/roles/r1", json={"code": "r1", "org_id": "org-1"})
            assert member.status_code == 403
            assert member.json()["detail"]["error_code"] == "PERMISSION_DENIED"

            holder["user"] = {"id": "u3", "auth_type": "jwt"}
            outsider = client.get("/api/authz/roles", params={"org_id": "org-1"})
            assert outsider.status_code == 403
    finally:
        db.reset()


def test_coverage_script_separates_guard_layer(monkeypatch):
    """仅设模块列表时，守卫面模块不得计入路由 enforce，也不得提示删白名单。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRAPE_AUTHZ_")}
    env.update({"GRAPE_AUTHZ_GLOBAL": "shadow",
                "GRAPE_AUTHZ_ENFORCE_MODULES": "org.member,org.role"})
    # rationale: 子进程全量扫描 authz 覆盖率上限 180s。
    res = subprocess.run(
        [sys.executable, str(SCRIPT)], check=False, cwd=str(ROOT),
        capture_output=True, text=True, timeout=180, env=env,
    )
    role = next(line for line in res.stdout.splitlines() if line.startswith("org.role "))
    assert role.split()[1] == "0/0/0"
    assert "STALE_ALLOWLIST  org.role" not in res.stdout
    assert "HALF_ON_ENFORCE  org.role" in res.stdout
    assert res.returncode == 1


def test_coverage_script_passes():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRAPE_AUTHZ_")}
    # rationale: 子进程全量扫描 authz 覆盖率上限 180s。
    res = subprocess.run(
        [sys.executable, str(SCRIPT)], check=False, cwd=str(ROOT),
        capture_output=True, text=True, timeout=180, env=env,
    )
    assert res.returncode == 0, res.stderr[-2000:]
    assert "RESULT: PASS" in res.stdout
    assert "2027-03-31" in res.stdout


def test_coverage_script_blocks_repo_enforce_on_vcs_sync_gate(monkeypatch, capsys):
    import scripts.authz_enforce_coverage as script
    from src.domains.authz import vcs_role_sync

    monkeypatch.setattr(script, "collect", lambda *a, **k: ({}, {}))
    monkeypatch.setattr(script, "load_shadow_allowlist", lambda: {})
    monkeypatch.setenv("GRAPE_AUTHZ_GLOBAL", "off")
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    monkeypatch.setenv("GRAPE_AUTHZ_ENFORCE_MODULES", "repo.code")
    monkeypatch.setattr(vcs_role_sync, "enforce_gate", lambda: {
        "ok": False, "alerts": ["snapshot_scan_failed"], "coverage": 1.0,
        "pending": 0, "unknown_ratio": 0.0, "last_run_at": "2026-12-24T00:00:00Z",
        "last_result": "ok", "thresholds": {},
    })
    assert script.main() == 1
    out = capsys.readouterr().out
    assert "VCS_SYNC_GATE_BLOCKED" in out
    assert "snapshot_scan_failed" in out

    monkeypatch.setattr(vcs_role_sync, "enforce_gate", lambda: {
        "ok": True, "alerts": [], "coverage": 1.0, "pending": 0,
        "unknown_ratio": 0.0, "last_run_at": "2026-12-24T00:00:00Z",
        "last_result": "ok", "thresholds": {},
    })
    assert script.main() == 0
    assert "VCS_SYNC_GATE_BLOCKED" not in capsys.readouterr().out
