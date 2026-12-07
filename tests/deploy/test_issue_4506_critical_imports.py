# -*- coding: utf-8 -*-
"""Issue #4506 回归：部署预检关键模块 import 探活（切流前 fail-closed）。

事故背景（2026-11-26T16:17:07Z）：部署包在 A 进程目录内瞬间缺
`src/domains/runtime/engine/health_scorer.py`，engine-status 请求期延迟 import
对 12 台 runtime（24 条绑定）批量报 `No module named`——部署预检当时只查契约/库/表，
缺件照样 PASS 并切流。

覆盖：
1. 真实仓库口径可导入 → `critical_imports` PASS，且 `run()` 包含该项；
2. `health_scorer` 不可导入（probe 注入 ImportError 语义）→ FAIL，退出码 1；
3. 真·部署包缺文件（模块名不存在）→ FAIL「不可解析」；
4. 文件在但导出符号被改 → FAIL「缺导出符号」；
5. mysql 部署入口复用同一探活，失败即 GATE FAIL，且在备份之前执行。
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
PREFLIGHT = SCRIPTS / "deploy_preflight.py"

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL  # noqa: E402

LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS grape_t_schema_migrations ("
    " version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT,"
    " duration_ms INTEGER, checksum TEXT)"
)
HEALTH_SCORER = "src.domains.runtime.engine.health_scorer"
ENGINE_HEALTH = "src.domains.runtime.engine.health"


def _load_preflight(name: str = "deploy_preflight_4506"):
    spec = importlib.util.spec_from_file_location(name, str(PREFLIGHT))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dp = _load_preflight()


# ---------------------------------------------------------------- fixtures ---
def _seed_healthy_db(path: Path) -> Path:
    """最小的「全绿」部署库（四表 + meta + 台账 + 一条盖章）。"""
    conn = sqlite3.connect(path)
    conn.executescript(PLATFORM_OBJECT_DDL)
    conn.execute("CREATE TABLE IF NOT EXISTS grape_t_repo_credentials (id TEXT, repo_key TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT, value TEXT)")
    conn.execute(LEDGER_DDL)
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at, duration_ms, checksum)"
        " VALUES ('202611170030','create-platform-object-tables','safe','2026-11-16 18:47:01',2,'')")
    conn.commit()
    conn.close()
    return path


def _seed_contracts(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "released").mkdir()
    (path / "released" / "2.2.0.json").write_text("{}", encoding="utf-8")
    for name in ("deprecated_endpoints.json", "deprecated_exemptions.json",
                 "openapi_baseline.json", "required_operations.json"):
        (path / name).write_text("{}", encoding="utf-8")
    return path


@pytest.fixture()
def healthy_env(tmp_path, monkeypatch):
    db = _seed_healthy_db(tmp_path / "ok.db")
    contracts = _seed_contracts(tmp_path / "contracts")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
    monkeypatch.delenv("DEVOPS_DB_NAME", raising=False)
    monkeypatch.delenv("GRAPE_CONTRACTS_DIR", raising=False)
    # nginx 探测不参与本用例结论：显式喂空配置来源，避免宿主机 conf.d 干扰
    monkeypatch.setattr(dp, "load_nginx_sources", lambda *a, **k: [])
    return {"db": db, "contracts": contracts}


# --------------------------------------------------------------- unit cases ---
class TestProbe:
    def test_real_repo_modules_importable(self):
        check = dp.check_critical_imports("mgmt")
        assert check.ok is True, check.detail
        assert HEALTH_SCORER in check.detail
        assert ENGINE_HEALTH in check.detail

    def test_engine_health_module_in_probe_list(self):
        """复审 Required：`runtime.public` 懒加载 `engine.health`，缺它也必须被探到。"""
        for domain in ("mgmt", "runtime"):
            modules = [t.module for t in dp.CRITICAL_IMPORTS[domain]]
            assert ENGINE_HEALTH in modules, modules
            target = next(t for t in dp.CRITICAL_IMPORTS[domain]
                          if t.module == ENGINE_HEALTH)
            assert {"engine_health_ok", "derive_runtime_health"} <= set(target.symbols)

    def test_missing_engine_health_fails_probe(self):
        def _probe(target):
            if target.module == ENGINE_HEALTH:
                return False, f"{target.module}: 模块不可解析（部署包缺文件）"
            return True, target.module

        check = dp.check_critical_imports("mgmt", probe=_probe)
        assert check.ok is False
        assert ENGINE_HEALTH in check.detail

    @pytest.mark.parametrize("role", ["servr", "unknown-domain", "insght"])
    def test_unknown_role_fails_closed(self, role):
        """复审 Required：未知角色不得静默 skip（mysql 入口会因此 fail-open）。"""
        check = dp.check_critical_imports(role)
        assert check.ok is False
        assert "未知进程角色" in check.detail
        assert "fail-closed" in check.hint

    def test_insight_role_skips_explicitly(self):
        """`insight` 是显式登记过的无清单域 → PASS + skip（与未知角色区分开）。"""
        check = dp.check_critical_imports("insight")
        assert check.ok is True
        assert check.detail.startswith("skip:")

    def test_role_alias_matches_systemd_units(self):
        """systemd 用 server/worker，代码域用 mgmt/runtime —— 探活清单必须对齐。"""
        for role, domain in (("server", "mgmt"), ("mgmt", "mgmt"),
                             ("worker", "runtime"), ("event", "runtime")):
            assert dp._domain_of_role(role) == domain
            assert [t.module for t in dp.CRITICAL_IMPORTS[domain]]

    def test_import_failure_fails_check(self):
        """health_scorer 不可导入（ImportError 语义）→ FAIL 且带出模块名。"""
        def _probe(target):
            if target.module == HEALTH_SCORER:
                return False, (f"{target.module}: import 失败（ModuleNotFoundError: "
                               f"No module named '{target.module}'）")
            return True, target.module

        check = dp.check_critical_imports("mgmt", probe=_probe)
        assert check.ok is False
        assert HEALTH_SCORER in check.detail
        assert "No module named" in check.detail
        assert "不要切流" in check.hint

    def test_probe_exception_is_fail_closed(self):
        """探活实现自身抛异常也必须判 FAIL（不允许静默放过）。"""
        def _boom(target):
            raise RuntimeError("probe exploded")

        check = dp.check_critical_imports("mgmt", probe=_boom)
        assert check.ok is False
        assert "探活异常" in check.detail

    def test_missing_module_file_is_unresolvable(self):
        """部署包缺文件（父包在、子模块文件不在）→ find_spec 返回 None → FAIL。"""
        ok, detail = dp._import_probe(
            dp.CriticalImport("src.domains.runtime.engine.health_scorer_not_deployed"))
        assert ok is False
        assert "不可解析" in detail
        assert "health_scorer_not_deployed" in detail

    def test_missing_symbol_detected(self):
        ok, detail = dp._import_probe(
            dp.CriticalImport(HEALTH_SCORER, ("no_such_symbol_4506",)))
        assert ok is False
        assert "缺导出符号" in detail
        assert "no_such_symbol_4506" in detail


class TestPreflightRun:
    def test_run_includes_critical_imports(self, healthy_env):
        checks = dp.run(str(healthy_env["db"]), "mgmt", str(healthy_env["contracts"]))
        by_name = {c.name: c for c in checks}
        assert "critical_imports" in by_name
        assert by_name["critical_imports"].ok is True, by_name["critical_imports"].detail

    def test_run_normalizes_systemd_role_e2e(self, healthy_env):
        """复审 Optional：`run(..., "server")` 端到端可用（别名在入口统一归一化）。"""
        checks = dp.run(str(healthy_env["db"]), "server", str(healthy_env["contracts"]))
        by_name = {c.name: c for c in checks}
        assert by_name["role_env"].ok is True, by_name["role_env"].detail
        assert by_name["role_env"].detail == "mgmt"
        assert by_name["critical_imports"].ok is True, by_name["critical_imports"].detail
        assert by_name["owned_tables_exist"].ok is True, by_name["owned_tables_exist"].detail

    def test_main_exit_zero_with_worker_alias(self, healthy_env, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", [
            "deploy_preflight.py", "--db-path", str(healthy_env["db"]),
            "--role", "worker", "--contracts-dir", str(healthy_env["contracts"]), "--json"])
        rc = dp.main()
        out = capsys.readouterr().out
        assert rc == 0, out
        assert '"role": "runtime"' in out, out

    def test_main_exit_one_on_unknown_role(self, healthy_env, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", [
            "deploy_preflight.py", "--db-path", str(healthy_env["db"]),
            "--role", "servr", "--contracts-dir", str(healthy_env["contracts"])])
        assert dp.main() == 1
        assert "FAIL  role_env" in capsys.readouterr().out

    def test_main_exit_zero_when_importable(self, healthy_env, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", [
            "deploy_preflight.py", "--db-path", str(healthy_env["db"]),
            "--role", "mgmt", "--contracts-dir", str(healthy_env["contracts"]), "--json"])
        assert dp.main() == 0
        out = capsys.readouterr().out
        assert '"critical_imports"' in out

    def test_main_exit_one_when_health_scorer_unimportable(self, healthy_env,
                                                          monkeypatch, capsys):
        """切流前 fail-closed：health_scorer 不可导入 → 退出码 1 且输出模块名。"""
        def _probe(target):
            if target.module == HEALTH_SCORER:
                return False, (f"{target.module}: 模块不可解析"
                               "（部署包缺文件或包路径不完整）")
            return True, target.module

        monkeypatch.setattr(dp, "_import_probe", _probe)
        monkeypatch.setattr(sys, "argv", [
            "deploy_preflight.py", "--db-path", str(healthy_env["db"]),
            "--role", "mgmt", "--contracts-dir", str(healthy_env["contracts"])])
        assert dp.main() == 1
        out = capsys.readouterr().out
        assert "FAIL  critical_imports" in out
        assert HEALTH_SCORER in out


class TestMysqlGateReuse:
    """mysql 后端入口（deploy_mysql_gate.py）必须复用同一探活实现。"""

    def test_gate_probe_reuses_preflight_check(self, monkeypatch):
        gate = _load_gate()
        called = {}

        def _fake_check(role):
            called["role"] = role
            return dp.Check("critical_imports").fail(
                "src.domains.runtime.engine.health_scorer: 模块不可解析")

        monkeypatch.setattr(sys.modules["deploy_preflight"], "check_critical_imports",
                            _fake_check, raising=False)
        with pytest.raises(gate.GateError) as exc:
            gate.phase_import_probe("mgmt")
        assert HEALTH_SCORER in str(exc.value)
        assert called["role"] == "mgmt"

    def test_gate_probe_passes_on_intact_package(self):
        gate = _load_gate()
        gate.phase_import_probe("mgmt")  # 不抛 = PASS

    def test_gate_probe_fails_on_unknown_role(self):
        """复审 Required：`--role typo` 必须 GATE FAIL，不得静默跳过进入备份。"""
        gate = _load_gate()
        with pytest.raises(gate.GateError) as exc:
            gate.phase_import_probe("servr")
        assert "未知进程角色" in str(exc.value)

    def test_gate_main_fails_on_unknown_role_before_backup(self, monkeypatch):
        gate = _load_gate()
        monkeypatch.setattr(gate, "phase_backup",
                            lambda *a, **k: pytest.fail("未知角色不得进入备份"))
        assert gate.main(["--dry-run", "--role", "servr"]) == 1

    def test_gate_main_runs_probe_before_backup(self, monkeypatch):
        gate = _load_gate()
        order: list[str] = []

        monkeypatch.setattr(gate, "phase_import_probe",
                            lambda role=None: order.append("probe"))
        monkeypatch.setattr(gate, "phase_backup",
                            lambda d, s: order.append("backup") or "fake.sql")
        monkeypatch.setattr(gate, "phase_shadow",
                            lambda *a, **k: order.append("shadow"))
        assert gate.main(["--dry-run"]) == 0
        assert order[:2] == ["probe", "backup"], order

    def test_gate_main_fails_when_probe_raises(self, monkeypatch):
        gate = _load_gate()

        def _boom(role=None):
            raise gate.GateError("关键模块 import 探活失败")

        monkeypatch.setattr(gate, "phase_import_probe", _boom)
        monkeypatch.setattr(gate, "phase_backup",
                            lambda *a, **k: pytest.fail("探活失败时不得进入备份/迁移"))
        assert gate.main(["--dry-run"]) == 1


def _load_gate():
    """以真实模块名加载 gate（其内部 `import deploy_preflight` 与 dp 指向同一对象）。"""
    if "deploy_preflight" not in sys.modules:
        sys.modules["deploy_preflight"] = dp
    if "deploy_mysql_gate" in sys.modules:
        return sys.modules["deploy_mysql_gate"]
    spec = importlib.util.spec_from_file_location(
        "deploy_mysql_gate", str(SCRIPTS / "deploy_mysql_gate.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["deploy_mysql_gate"] = mod
    spec.loader.exec_module(mod)
    return mod
