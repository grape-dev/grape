"""REQ-04/05：authz_doctor 与 owner 恢复 CLI 的退出码/写入语义。"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _env(db_path: Path) -> dict:
    return dict(os.environ, GRAPE_AUTHZ_DB=str(db_path))


def _seed(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    service.upsert_subject("grape:9", "human")
    return service


def _run(script: str, args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
    )


def test_doctor_passes_on_healthy_db(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    res = _run("authz_doctor.py", ["--json"], _env(tmp_path / "authz.sqlite"))
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["result"] == "PASS"


def test_owner_recovery_dry_run_does_not_write(tmp_path, monkeypatch):
    service = _seed(tmp_path, monkeypatch)
    res = _run("authz_recover_owner.py", [
        "--org", "acme", "--user", "9", "--reason", "test recovery",
    ], _env(tmp_path / "authz.sqlite"))
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["dry_run"] is True
    assert not [r for r in service.list_bindings("org:acme") if r["bundle_code"] == "org-owner"]


def test_owner_recovery_apply_and_refuse_when_owner_exists(tmp_path, monkeypatch):
    service = _seed(tmp_path, monkeypatch)
    env = _env(tmp_path / "authz.sqlite")
    args = [
        "--org", "acme", "--user", "9", "--reason", "test recovery",
        "--apply", "--confirm", "acme", "--audit-out", str(tmp_path / "audit.log"),
    ]
    res = _run("authz_recover_owner.py", args, env)
    assert res.returncode == 0, res.stderr
    owners = [r for r in service.list_bindings("org:acme") if r["bundle_code"] == "org-owner"]
    assert len(owners) == 1 and owners[0]["status"] == "active"
    assert (tmp_path / "audit.log").exists()

    again = _run("authz_recover_owner.py", args, env)
    assert again.returncode == 2, again.stderr


def test_plugin_lint_declared_capability_passes(tmp_path):
    manifest = {
        "capabilities": [{
            "code": "repo.code.read", "method": "GET", "path": "/api/plugin/demo/read",
        }],
        "routes": ["/api/plugin/demo/read"],
    }
    (tmp_path / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    res = _run("authz_plugin_lint.py", ["--dir", str(tmp_path), "--json"], dict(os.environ))
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["result"] == "PASS"


def test_plugin_lint_unknown_code_fails(tmp_path):
    manifest = {"capabilities": [{"code": "repo.code.nope", "path": "/api/plugin/x"}]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    res = _run("authz_plugin_lint.py", ["--dir", str(tmp_path), "--json"], dict(os.environ))
    assert res.returncode == 1
    assert "UNKNOWN_CAPABILITY" in res.stdout


def test_preflight_go_and_backup(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    out = tmp_path / "backup.json"
    res = _run("authz_preflight.py", ["--json", "--backup-out", str(out), "--apply-backup"],
               _env(tmp_path / "authz.sqlite"))
    assert res.returncode == 0, res.stdout + res.stderr
    report = json.loads(res.stdout)
    assert report["result"] == "GO"
    assert out.exists()


def test_simulate_add_bundle_is_read_only(tmp_path, monkeypatch):
    service = _seed(tmp_path, monkeypatch)
    res = _run("authz_simulate.py", [
        "--subject", "grape:9", "--scope", "org:acme", "--add-bundle", "repo-admin", "--json",
    ], _env(tmp_path / "authz.sqlite"))
    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)
    assert "repo.code.read" in report["added"]
    assert not [r for r in service.list_bindings("org:acme") if r["bundle_code"] == "repo-admin"]


def test_dump_restore_round_trip(tmp_path, monkeypatch):
    service = _seed(tmp_path, monkeypatch)
    service.grant("grape:9", "org-owner", "org:acme")
    db_path = tmp_path / "authz.sqlite"
    env = _env(db_path)
    dump = tmp_path / "dump.json"
    res = _run("authz_db_dump.py", ["--db", str(db_path), "--apply", "--out", str(dump)], env)
    assert res.returncode == 0, res.stdout + res.stderr

    from src.domains.authz import db

    db.conn().execute("DELETE FROM grape_t_auth_binding")
    db.conn().commit()
    assert not service.list_bindings("org:acme")

    res = _run("authz_restore.py", [
        "--file", str(dump), "--apply", "--confirm", "restore",
    ], env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert [r for r in service.list_bindings("org:acme") if r["bundle_code"] == "org-owner"]


def test_plugin_gate_startup_scan(tmp_path):
    from src.api.authz_plugin_gate import check_caps, scan

    assert check_caps(None)["declared"] is False
    assert check_caps([{"code": "bad.code"}])["errors"]
    assert check_caps([{"code": "repo.code.read"}])["errors"] == []

    plugin = tmp_path / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        json.dumps({"authz_capabilities": [{"code": "bad.code"}]}), encoding="utf-8"
    )
    report = scan(tmp_path / "plugins")
    assert report["files"] == 1 and report["errors"]