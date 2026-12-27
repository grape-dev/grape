from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "deploy_preflight.py"

sys.path.insert(0, str(ROOT))
from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL

LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS grape_t_schema_migrations ("
    " version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT,"
    " duration_ms INTEGER, checksum TEXT)"
)
REQUIRED = (
    "grape_t_oauth_channels", "grape_t_repo_platforms",
    "grape_t_channel_repo_link", "grape_t_user_repo_platform_link",
)


def _seed_db(path: Path, *, tables: bool = True, ledger_rows: bool = True,
             drop: tuple[str, ...] = (), keep_meta: bool = True) -> Path:
    conn = sqlite3.connect(path)
    if tables:
        conn.executescript(PLATFORM_OBJECT_DDL)
        conn.execute("CREATE TABLE IF NOT EXISTS grape_t_repo_credentials ("
                     " id TEXT, repo_key TEXT, cred_type TEXT, value TEXT)")
        if keep_meta:
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT, value TEXT)")
    conn.execute(LEDGER_DDL)
    if ledger_rows:
        conn.execute(
            "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at, duration_ms, checksum)"
            " VALUES ('202611170030','create-platform-object-tables','safe','2026-11-16 18:47:01',2,'')")
    for t in drop:
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.commit()
    conn.close()
    return path


def _run(path: Path, role: str | None, *, json_out: bool = False,
         contracts_dir: Path | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("GRAPE_PROCESS_ROLE", "DEVOPS_DB_NAME")
           and not k.startswith("GRAPE_DSN_") and k != "GRAPE_DOMAIN_LIB"
           and k != "GRAPE_CONTRACTS_DIR"}
    if role:
        env["GRAPE_PROCESS_ROLE"] = role
    env["DEVOPS_DB_BACKEND"] = "sqlite"
    cmd = [sys.executable, str(SCRIPT), "--db-path", str(path), "--warn-only"]
    if contracts_dir is not None:
        cmd += ["--contracts-dir", str(contracts_dir)]
    if json_out:
        cmd.append("--json")
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)


def test_preflight_passes_on_healthy_db(tmp_path):
    db = _seed_db(tmp_path / "ok.db")
    r = _run(db, "mgmt", json_out=True)
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    assert data["pass"] is True
    assert {c["check"] for c in data["checks"]} >= {
        "role_env", "contracts_registry", "db_reachable", "migration_ledger",
        "ledger_vs_registry", "owned_tables_exist"}


def test_preflight_fails_when_ledger_claims_but_table_missing(tmp_path):
    db = _seed_db(tmp_path / "lie.db", drop=("grape_t_user_repo_platform_link",))
    r = _run(db, "mgmt")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "grape_t_user_repo_platform_link" in r.stdout
    assert "202611170041" in r.stdout


def test_preflight_fails_without_role(tmp_path):
    db = _seed_db(tmp_path / "norole.db")
    r = _run(db, None)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "角色未设置" in r.stdout


def test_preflight_fails_on_empty_ledger(tmp_path):
    db = _seed_db(tmp_path / "empty.db", ledger_rows=False)
    r = _run(db, "mgmt")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "台账为空" in r.stdout
    assert "runtime" in r.stdout


def test_preflight_fails_when_single_db_meta_missing(tmp_path):
    db = _seed_db(tmp_path / "nometa.db", keep_meta=False, drop=("meta",))
    r = _run(db, "runtime")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "meta" in r.stdout

def test_preflight_fails_when_contracts_registry_missing(tmp_path):
    db = _seed_db(tmp_path / "ok.db")
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    r = _run(db, "mgmt", contracts_dir=contracts)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "契约登记表" in r.stdout
    assert "contracts" in r.stdout


def _seed_contracts(path: Path, *, omit: str | None = None) -> Path:
    path.mkdir(parents=True)
    (path / "released").mkdir()
    (path / "released" / "2.2.0.json").write_text("{}", encoding="utf-8")
    for name in ("deprecated_endpoints.json", "deprecated_exemptions.json",
                 "openapi_baseline.json", "required_operations.json"):
        if name == omit:
            continue
        (path / name).write_text("{}", encoding="utf-8")
    return path


@pytest.mark.parametrize("omitted", ["openapi_baseline.json", "required_operations.json"])
def test_preflight_fails_when_completeness_gate_input_missing(tmp_path, omitted):
    db = _seed_db(tmp_path / "ok.db")
    contracts = _seed_contracts(tmp_path / "contracts", omit=omitted)
    r = _run(db, "mgmt", contracts_dir=contracts)
    assert r.returncode == 1, r.stdout + r.stderr
    assert omitted in r.stdout


def test_preflight_passes_when_contracts_complete(tmp_path):
    db = _seed_db(tmp_path / "ok.db")
    contracts = _seed_contracts(tmp_path / "contracts")
    r = _run(db, "mgmt", contracts_dir=contracts, json_out=True)
    assert r.returncode == 0, r.stdout + r.stderr
    check = next(c for c in json.loads(r.stdout)["checks"]
                 if c["check"] == "contracts_registry")
    assert check["ok"] is True, check


def _load_deploy_preflight():
    import importlib.util

    name = "deploy_preflight_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _cluster_conf_text() -> str:
    return (ROOT / "deploy" / "nginx-grape-cluster.conf").read_text(encoding="utf-8")


def test_preflight_route_check_recognizes_a2a_base_sha_to_worker():
    """Issue #7649：/api/a2a/base-sha 分流归 worker，四进程网关在场性校验通过。"""
    mod = _load_deploy_preflight()
    check = mod.check_upstream_role_sources(
        [mod.NginxSource("cluster", _cluster_conf_text())])
    assert check.ok is True, check.detail
    assert "缺 location /api/a2a/base-sha" not in check.detail


def test_preflight_route_check_flags_missing_a2a_base_sha_location():
    """Issue #7649：模板漏掉 base-sha 分流时必须点名 warn，而不是静默通过。"""
    mod = _load_deploy_preflight()
    text = _cluster_conf_text().replace(
        "location /api/a2a/base-sha/", "location /api/a2a/_removed/")
    check = mod.check_upstream_role_sources(
        [mod.NginxSource("cluster", text)])
    assert "缺 location /api/a2a/base-sha" in check.detail
