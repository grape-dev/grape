"""DB 真源安全密钥环（mgmt 自有表 grape_t_security_keyring 加密存储 + 首次导入 + 文件兼容回退）。"""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path

import pytest

from src.kernel import crypto as _crypto
from src.kernel import security_config as sc
from src.kernel import security_rotation as rot
from src.kernel import security_keyring_store as store


@pytest.fixture(autouse=True)
def _db_keyring_env(monkeypatch):
    key = base64.urlsafe_b64encode(b"k" * 32).decode()
    monkeypatch.setenv("GRAPE_KEYRING_LOCAL_ADMIN", "1")
    from src.kernel import security_audit as _sa
    _sa.set_local_admin_process(True)
    monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY", key)
    _crypto._key = None
    _crypto._aesgcm = None
    _reset_sc()
    # 确保测试库存在 mgmt 密钥环表并清理本用例行
    from src.kernel import db_registry
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute(store.TABLE_DDL)
            c.execute("DELETE FROM grape_t_security_keyring WHERE key_name=?",
                      (store.META_KEY,))
    except Exception:
        pass
    _reset_sc()
    yield
    _sa.set_local_admin_process(False)
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_security_keyring WHERE key_name=?",
                      (store.META_KEY,))
    except Exception:
        pass
    _reset_sc()
    _crypto._key = None
    _crypto._aesgcm = None


def _reset_sc():
    sc._config = None
    sc._config_sig = None
    sc._loaded_config = None
    sc._loaded_path = None
    sc._loaded_storage = "file"
    sc._last_check = 0.0
    sc._clear_pool_parse_caches()


def _cfg(tmp_path, kid="j1", secret="J" * 48, env="development"):
    return {
        "env": env,
        "credential_keys": "ck1:" + base64.b64encode(b"c" * 32).decode(),
        "jwt": {"secret_keys": f"{kid}:{secret}", "kid_current": kid},
        "admin_jwt": {"secret_keys": f"a1:{'A' * 48}", "kid_current": "a1"},
        "llm_broker": {"secret_keys": f"b1:{'L' * 48}", "kid_current": "b1"},
        "key_rotation": {
            "enabled": True, "mode": "single_host", "propagation_seconds": 0,
            "domains": {
                "jwt": {"enabled": True, "interval_days": 30, "grace_days": 0},
                "admin_jwt": {"enabled": False},
                "llm_broker": {"enabled": False, "grace_minutes": 70},
            },
        },
    }


def _write(path, cfg):
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _meta_raw():
    from src.kernel import db_registry
    with db_registry.cursor_for("mgmt") as c:
        row = c.execute(
            "SELECT value FROM grape_t_security_keyring WHERE key_name=?",
            (store.META_KEY,)).fetchone()
    return (row[0] if row else "") or ""


def test_import_encrypts_and_loads_after_file_removed(tmp_path, monkeypatch):
    path = tmp_path / "security.json"
    cfg = _cfg(tmp_path, env="production")
    _write(path, cfg)
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()

    summary = store.bootstrap_from_file(str(path))
    assert summary["applied"] is True
    raw = _meta_raw()
    assert raw.startswith(store.ENC_PREFIX)
    assert "J" * 48 not in raw
    assert "secret_keys" not in raw  # 整个配置被加密，不透明文结构
    assert store.decode_config(raw)["jwt"]["kid_current"] == "j1"

    path.unlink()
    sc.reload()
    assert sc.is_production() is True
    assert sc.get_jwt_secret_keys() == "j1:" + "J" * 48
    assert sc.get_security_storage() == "db"
    assert rot.rotation_status()["storage"] == "db"
    assert rot.rotation_status()["config_exists"] is True

    # 仅改 DB 即可热更新（不依赖本地文件）
    cfg2 = _cfg(tmp_path, kid="j2", secret="K" * 48, env="production")
    sc.write_db_security_config(cfg2)
    assert sc.get_jwt_secret_keys() == "j2:" + "K" * 48
    assert rot.rotation_status()["domains"]["jwt"]["kid_current"] == "j2"


def test_rotation_writes_db_only_no_file_or_lock_or_backup(tmp_path, monkeypatch):
    path = tmp_path / "security.json"
    cfg = _cfg(tmp_path)
    _write(path, cfg)
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()
    store.bootstrap_from_file(str(path))
    path.unlink()
    _reset_sc()

    fake_leader = {"locked": True}
    monkeypatch.setattr(rot, "acquire_lock", lambda *a, **k: fake_leader["locked"])
    monkeypatch.setattr(rot, "release_lock", lambda *a, **k: True)
    monkeypatch.setattr(rot, "_sleep", lambda *a, **k: None)

    import datetime
    now = datetime.datetime(2026, 1, 1, 0, 0, 0)
    r1 = rot.run_due_rotations(now=now, config_path=str(path))
    assert r1["ok"] is True
    # baseline 只写 DB，不创建本地 security.json/.bak/.lock
    r2 = rot.run_due_rotations(now=now + datetime.timedelta(days=31), config_path=str(path))
    assert r2["ok"] is True
    assert r2.get("backup_path") in (None, "")
    assert not path.exists()
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []

    loaded = store.decode_config(_meta_raw())
    assert loaded["jwt"]["kid_current"] != "j1"
    assert "j1:" not in loaded["jwt"]["secret_keys"]  # grace_days=0 已 prune
    sc.reload()
    assert sc.get_jwt_secret_keys() == loaded["jwt"]["secret_keys"]


def test_db_decrypt_failure_is_fail_closed_for_store(tmp_path):
    cfg = _cfg(tmp_path)
    raw = store.encode_config(cfg)
    # 篡改密文/换 KEK 都必须报错，不能静默返回空配置
    with pytest.raises(store.SecurityKeyringStoreError):
        store.decode_config(raw[:-4] + "AAAA")
    with pytest.raises(store.SecurityKeyringStoreError):
        store.decode_config("plain-json")


def test_no_db_row_keeps_file_source_compatible(tmp_path, monkeypatch):
    path = tmp_path / "security.json"
    cfg = _cfg(tmp_path)
    cfg["env"] = "development"
    _write(path, cfg)
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()
    assert sc.get_security_storage() == "file"
    assert sc.get_jwt_secret_keys() == "j1:" + "J" * 48
    assert rot.rotation_status()["storage"] == "file"


def test_cli_import_db_command(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    path = tmp_path / "security.json"
    _write(path, _cfg(tmp_path, env="production"))
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()

    script = Path(__file__).resolve().parents[2] / "scripts" / "rotate_security_keys.py"
    spec = importlib.util.spec_from_file_location("rotate_security_keys_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.main(["--import-db", "--config", str(path), "--dry-run"]) == 0
    assert not _meta_raw()
    out = capsys.readouterr().out
    assert "applied=False" in out and "J" * 48 not in out

    assert mod.main(["--import-db", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "applied=True" in out and "J" * 48 not in out
    assert _meta_raw().startswith(store.ENC_PREFIX)
    path.unlink()
    sc.reload()
    assert sc.get_security_storage() == "db"
    assert sc.get_jwt_secret_keys() == "j1:" + "J" * 48


def test_import_conflict_requires_force_and_is_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "security.json"
    cfg = _cfg(tmp_path)
    _write(path, cfg)
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()
    first = store.bootstrap_from_file(str(path))
    assert first["applied"] is True
    again = store.bootstrap_from_file(str(path))
    assert again["applied"] is False and again["already_present"] is True
    # 旧文件与新 DB 内容不同：默认拒绝覆盖，防误用旧文件回滚密钥
    cfg2 = _cfg(tmp_path, kid="j9", secret="Z" * 48)
    _write(path, cfg2)
    with pytest.raises(store.SecurityKeyringStoreError, match="--force"):
        store.bootstrap_from_file(str(path))
    forced = store.bootstrap_from_file(str(path), force=True)
    assert forced["applied"] is True
    assert store.decode_config(_meta_raw())["jwt"]["kid_current"] == "j9"


def test_cli_preflight_reports_missing_production_keys_without_secrets(
        tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    for name in ("JWT_SECRET", "ADMIN_JWT_SECRET", "GRAPE_LLM_TOKEN_SECRET",
                 "GRAPE_HOST_ENV"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "security.json"
    path.write_text(json.dumps({"env": "production"}), encoding="utf-8")
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()
    script = Path(__file__).resolve().parents[2] / "scripts" / "rotate_security_keys.py"
    spec = importlib.util.spec_from_file_location("rotate_security_keys_cli_pf", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rc = mod.main(["--preflight", "--json", "--config", str(path)])
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc == 1 and payload["ok"] is False
    assert any(e.startswith("credential_keys:") for e in payload["errors"])
    assert any(e.startswith("admin_jwt:") for e in payload["errors"])
    assert any(e.startswith("user_jwt_pool:") for e in payload["errors"])
    assert any("JWT_SECRET" in w for w in payload["warnings"])
    assert "J" * 48 not in out


def test_keyring_store_reads_only_mgmt_table_not_runtime_meta(monkeypatch):
    """A11 复审：读路径不查 runtime meta 表（旧行存在也不读）。"""
    import base64
    from src.kernel import db as _db
    from src.kernel import db_registry
    from src.kernel import crypto as _crypto
    key = base64.urlsafe_b64encode(b"k" * 32).decode()
    monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY", key)
    _crypto._key = None
    _crypto._aesgcm = None
    legacy_raw = store.encode_config(_cfg(Path("/tmp")))
    meta_tbl = _db.table(_db.SCHEMA_RUNTIME, "meta")
    try:
        with db_registry.cursor_for("runtime", write=True) as c:
            c.execute(
                f"CREATE TABLE IF NOT EXISTS {meta_tbl} ("
                "`key` VARCHAR(128) PRIMARY KEY, value LONGTEXT)")
            c.execute(
                f"INSERT INTO {meta_tbl} (`key`, value) VALUES (?, ?) "
                "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value",
                (store.META_KEY, legacy_raw))
    except Exception:
        pytest.skip("runtime meta table unavailable in test topology")
    try:
        state, raw, err = store.read_raw_state()
        assert state == "absent"
        assert raw == "" and not err
    finally:
        try:
            with db_registry.cursor_for("runtime", write=True) as c:
                c.execute(f"DELETE FROM {meta_tbl} WHERE `key`=?", (store.META_KEY,))
        except Exception:
            pass


def test_migration_202612200001_only_creates_mgmt_table_without_runtime_access(monkeypatch):
    """A11 复审：mgmt 迁移只建自己的表，不读取 runtime meta（遗留行由运维脚本搬运）。"""
    from src.kernel import db as _db
    from src.kernel import db_registry
    from src.domains.mgmt.migrations import security_keyring_table as migration
    legacy_raw = store.encode_config(_cfg(Path("/tmp")))
    meta_tbl = _db.table(_db.SCHEMA_RUNTIME, "meta")
    try:
        with db_registry.cursor_for("runtime", write=True) as c:
            c.execute(
                f"CREATE TABLE IF NOT EXISTS {meta_tbl} ("
                "`key` VARCHAR(128) PRIMARY KEY, value LONGTEXT)")
            c.execute(
                f"INSERT INTO {meta_tbl} (`key`, value) VALUES (?, ?) "
                "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value",
                (store.META_KEY, legacy_raw))
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute(store.TABLE_DDL)
            c.execute("DELETE FROM grape_t_security_keyring WHERE key_name=?",
                      (store.META_KEY,))
        migration.ensure_table()
        assert _meta_raw() == ""  # 不自动跨域搬运
        migration.ensure_table()  # 幂等
        assert _meta_raw() == ""
    finally:
        try:
            with db_registry.cursor_for("runtime", write=True) as c:
                c.execute(f"DELETE FROM {meta_tbl} WHERE `key`=?", (store.META_KEY,))
        except Exception:
            pass
        try:
            with db_registry.cursor_for("mgmt", write=True) as c:
                c.execute("DELETE FROM grape_t_security_keyring WHERE key_name=?",
                          (store.META_KEY,))
        except Exception:
            pass

def test_rotation_emit_audit_and_metrics_without_secret_material(tmp_path, monkeypatch):
    """A13/C3 复审：轮换写后产出审计事件与非敏感指标。"""
    import datetime
    from prometheus_client import CollectorRegistry
    from src.kernel import security_audit, security_rotation_metrics as metrics
    path = tmp_path / "security.json"
    _write(path, _cfg(tmp_path))
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    _reset_sc()
    store.bootstrap_from_file(str(path))
    path.unlink()
    _reset_sc()
    fake_leader = {"locked": True}
    monkeypatch.setattr(rot, "acquire_lock", lambda *a, **k: fake_leader["locked"])
    monkeypatch.setattr(rot, "release_lock", lambda *a, **k: True)
    monkeypatch.setattr(rot, "_sleep", lambda *a, **k: None)
    events = []
    security_audit.register_writer(lambda *a, **k: events.append((a, k)))
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        now = datetime.datetime(2026, 1, 1, 0, 0, 0)
        r = rot.run_due_rotations(now=now, dry_run=False, config_path=str(path),
                                  trigger="cli")
        assert r["ok"] is True
        rot_events = [k for a, k in events if a and a[0] == "security_key_rotation"]
        assert rot_events, "expected security_key_rotation audit event"
        detail = rot_events[0].get("detail") or {}
        assert detail.get("operation") == "run_due"
        assert detail.get("domain") == "jwt"
        assert detail.get("outcome") == "applied"
        assert detail.get("mode") == "single_host"
        # 审计 detail 不含密钥材料/路径
        for a, k in events:
            detail = k.get("detail") or (a[2] if len(a) > 2 else {})
            blob = json.dumps(detail, ensure_ascii=False, default=str)
            assert "J" * 48 not in blob and str(tmp_path) not in blob
        assert reg.get_sample_value(
            metrics.METRIC_RUNS,
            {"domain": "jwt", "operation": "run_due",
             "outcome": "applied", "mode": "single_host"}) == 1.0
        assert reg.get_sample_value(
            metrics.METRIC_KEYRING_WRITES, {"source": "rotation"}) >= 1.0
    finally:
        metrics.reset_for_tests()
        security_audit.register_writer(None)


def test_single_host_file_rotation_metrics_applied(tmp_path, monkeypatch):
    """CS5-16：single_host + 文件存储自动轮换的指标必须是 applied 且刷新 last_success。"""
    import datetime
    from prometheus_client import CollectorRegistry
    from src.kernel import security_audit, security_rotation_metrics as metrics
    path = tmp_path / "security.json"
    _write(path, _cfg(tmp_path))
    monkeypatch.setattr(sc, "_SECURITY_CONFIG_PATH", str(path))
    monkeypatch.setattr(rot, "_storage_is_db", lambda: False)
    monkeypatch.setattr(rot, "_reload_runtime", lambda: None)
    _reset_sc()
    security_audit.register_writer(None)
    events = []
    security_audit.register_writer(lambda *a, **k: events.append((a, k)))
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        now = datetime.datetime(2026, 1, 1, 0, 0, 0)
        r = rot.run_due_rotations(now=now, dry_run=False, config_path=str(path),
                                  trigger="cli")
        assert r["ok"] is True and r["applied"] is True and r["dry_run"] is False
        assert reg.get_sample_value(
            metrics.METRIC_RUNS,
            {"domain": "jwt", "operation": "run_due",
             "outcome": "applied", "mode": "single_host"}) == 1.0
        assert reg.get_sample_value(
            metrics.METRIC_LAST_SUCCESS, {"domain": "jwt"}) is not None
        assert any(a and a[0] == "security_key_rotation" for a, _ in events)
    finally:
        metrics.reset_for_tests()
        security_audit.register_writer(None)

def test_keyring_store_uses_mgmt_contract_not_direct_mgmt_db(tmp_path, monkeypatch):
    """A11 契约化：kernel 读写密钥环只经 MgmtService，不再直连 mgmt 库。"""
    import inspect
    import src.kernel.provider as provider

    src = inspect.getsource(store)
    assert "read_cursor_for" not in src and "cursor_for" not in src

    calls = []

    class _FakeMgmt:
        def get_security_keyring_raw(self):
            calls.append("get")
            return {"state": "ok", "raw": "secenc1:contract", "error": ""}

        def save_security_keyring_raw(self, raw):
            calls.append(("save", raw))
            return raw

    monkeypatch.setattr(provider, "get_mgmt_service", lambda: _FakeMgmt())
    assert store.read_raw_state() == ("ok", "secenc1:contract", "")
    encoded = store.write_config(_cfg(tmp_path))
    assert calls[0] == "get" and calls[1][0] == "save"
    assert calls[1][1] == encoded

def test_security_keyring_write_contract_rejects_non_mgmt_domain(monkeypatch):
    """A11 最小权限：runtime/insight/worker 不能借 MgmtServiceLocal 改 mgmt 密钥环。"""
    import src.kernel.gsb.provider as provider
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.contracts.remote.mgmt_remote import MgmtServiceRemote

    monkeypatch.setattr(provider, "caller_domain", lambda: "runtime")
    svc = MgmtServiceLocal()
    with pytest.raises(PermissionError):
        svc.save_security_keyring_raw("secenc1:forged")
    with pytest.raises(PermissionError):
        svc.ensure_security_keyring_table()

    monkeypatch.setattr(provider, "caller_domain", lambda: "insight")
    with pytest.raises(PermissionError):
        svc.save_security_keyring_raw("secenc1:forged")

    # CS8-03：mgmt 域放行分支必须验证真实写入/读取行为（而不是恒真的 callable 断言）
    monkeypatch.setattr(provider, "caller_domain", lambda: "mgmt")
    assert svc.ensure_security_keyring_table() is None
    assert svc.save_security_keyring_raw("secenc1:forged") == "secenc1:forged"
    assert svc.get_security_keyring_raw()["raw"] == "secenc1:forged"

    # None 但无显式本地入口标记：拒绝（未配置域角色的生产进程不得视为本地运维）
    monkeypatch.setattr(provider, "caller_domain", lambda: None)
    monkeypatch.delenv("GRAPE_KEYRING_LOCAL_ADMIN", raising=False)
    with pytest.raises(PermissionError):
        svc.save_security_keyring_raw("secenc1:x")

    # None + 显式本地入口标记（CLI/测试/single 进程）：放行分支验证真实行为
    monkeypatch.setenv("GRAPE_KEYRING_LOCAL_ADMIN", "1")
    assert svc.save_security_keyring_raw("secenc1:x") == "secenc1:x"
    assert svc.get_security_keyring_raw()["raw"] == "secenc1:x"

    remote = MgmtServiceRemote()
    with pytest.raises(RuntimeError):
        remote.get_security_keyring_raw()
    with pytest.raises(RuntimeError):
        remote.save_security_keyring_raw("secenc1:x")

def test_mgmt_local_keyring_contract_roundtrip_and_states(monkeypatch):
    """CS8-02：Local 契约四方法端到端（建表→写→读→更新→删除→异常）。"""
    import src.kernel.gsb.provider as provider
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.kernel import db_registry

    monkeypatch.setattr(provider, "caller_domain", lambda: "mgmt")
    svc = MgmtServiceLocal()
    svc.ensure_security_keyring_table()  # 幂等建表（可重复调用）
    svc.ensure_security_keyring_table()
    assert svc.verify_security_keyring_table() is True

    assert svc.get_security_keyring_raw()["state"] == "absent"
    svc.save_security_keyring_raw("secenc1:first")
    res = svc.get_security_keyring_raw()
    assert res == {"state": "ok", "raw": "secenc1:first", "error": ""}
    svc.save_security_keyring_raw("secenc1:second")  # UPDATE 分支
    assert svc.get_security_keyring_raw()["raw"] == "secenc1:second"

    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(f"DELETE FROM {store.TABLE_NAME} WHERE key_name=?", (store.META_KEY,))
    assert svc.get_security_keyring_raw()["state"] == "absent"

    def boom(domain):
        raise RuntimeError("db down")

    monkeypatch.setattr(db_registry, "read_cursor_for", boom)
    assert svc.get_security_keyring_raw() == {
        "state": "unavailable", "raw": "", "error": "RuntimeError: db down"}
    with pytest.raises(RuntimeError):
        svc.verify_security_keyring_table()


def test_verify_table_shared_sqlite_and_mysql_branches(monkeypatch):
    """CS1-14/CS8-02：共享表存在性校验覆盖 SQLite 缺表/存在与 MySQL 方言分支。"""
    import sqlite3
    from src.kernel import session_manager

    conn = sqlite3.connect(":memory:")
    assert store.verify_table(conn) is False
    conn.execute(store.TABLE_DDL)
    assert store.verify_table(conn) is True
    conn.close()

    class _FakeCursor:
        def __init__(self, row):
            self.sql = []
            self.row = row
        def execute(self, sql, params=()):
            self.sql.append((sql, params))
            return self
        def fetchone(self):
            return self.row

    class _FakeConn:
        def __init__(self, row):
            self.c = _FakeCursor(row)
        def execute(self, sql, params=()):
            return self.c.execute(sql, params)

    monkeypatch.setattr(session_manager, "_is_mysql_backend", lambda: True)
    conn_mysql = _FakeConn((1,))
    assert store.verify_table(conn_mysql) is True
    assert store.verify_table(_FakeConn(None)) is False


def test_verify_table_contract_logs_and_reraises_unexpected_db_error(
        monkeypatch, caplog):
    """CS3-01：Local 表校验异常记录 warning 并保留错误语义；store 包装层告警返回 False。"""
    import logging
    import src.kernel.provider as provider
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.kernel import db_registry

    def boom(domain):
        raise RuntimeError("db down")

    monkeypatch.setattr(db_registry, "read_cursor_for", boom)
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        with pytest.raises(RuntimeError):
            MgmtServiceLocal().verify_security_keyring_table()
    assert any("security_keyring table verify failed" in r.message for r in caplog.records)

    class _Svc:
        def verify_security_keyring_table(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(provider, "get_mgmt_service", lambda: _Svc())
    assert store.verify_table() is False


def test_read_raw_state_assembly_failure_warns_and_marks_error(monkeypatch, caplog):
    """CS5-16：契约装配失败不伪装成普通无 DB 行，限频 warning + assembly 错误前缀。"""
    import logging
    import src.kernel.provider as provider
    from src.kernel.ports import PortNotBound

    def boom():
        raise PortNotBound("pipeline")

    monkeypatch.setattr(store, "_last_assembly_warn", None)
    monkeypatch.setattr(provider, "get_mgmt_service", boom)
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        state, raw, err = store.read_raw_state()
    assert (state, raw) == ("unavailable", "")
    assert err.startswith("assembly: PortNotBound")
    assert any("装配失败" in r.message for r in caplog.records)

def test_verify_table_contract_assembly_and_remote_fail_closed_warn(
        monkeypatch, caplog):
    """CS2-05/CS3-01：装配/Remote 失败在包装层补限频 warning 并返回 False。"""
    import logging
    import src.kernel.provider as provider
    from src.kernel.ports import PortNotBound

    monkeypatch.setattr(store, "_last_verify_warn", None)

    class _SvcPort:
        def verify_security_keyring_table(self):
            raise PortNotBound("pipeline")

    monkeypatch.setattr(provider, "get_mgmt_service", lambda: _SvcPort())
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        assert store.verify_table() is False
    assert any("表校验契约失败" in r.message for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(store, "_last_verify_warn", None)

    from src.kernel.security_keyring_store import SecurityKeyringRemoteUnavailable

    class _SvcRemote:
        def verify_security_keyring_table(self):
            raise SecurityKeyringRemoteUnavailable(
                "security_keyring table check requires the mgmt Local provider")

    monkeypatch.setattr(provider, "get_mgmt_service", lambda: _SvcRemote())
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        assert store.verify_table() is False
    assert any("表校验契约失败" in r.message for r in caplog.records)


def test_local_admin_context_and_cli_only_write_commands(monkeypatch):
    """CS5-16/CS8-08：共享能力常量 + 上下文恢复，只读写命令才提权。"""
    import importlib.util
    from pathlib import Path
    from src.kernel import security_audit as sa

    monkeypatch.delenv(sa.KEYRING_LOCAL_ADMIN_ENV, raising=False)
    assert sa.keyring_local_admin_enabled() is False
    with sa.local_admin_context():
        assert sa.keyring_local_admin_enabled() is True
    assert sa.keyring_local_admin_enabled() is False
    assert sa.KEYRING_LOCAL_ADMIN_ENV not in sa.strip_keyring_local_admin_env({
        sa.KEYRING_LOCAL_ADMIN_ENV: "1", "KEEP": "x"})

    script = Path(__file__).resolve().parents[2] / "scripts" / "rotate_security_keys.py"
    spec = importlib.util.spec_from_file_location("rotate_security_keys_cli_guard", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    parser = mod._build_parser()
    assert mod._needs_local_admin(parser.parse_args(["--status"])) is False
    assert mod._needs_local_admin(parser.parse_args(["--preflight"])) is False
    assert mod._needs_local_admin(parser.parse_args(["--rotate", "jwt", "--dry-run"])) is False
    assert mod._needs_local_admin(parser.parse_args(["--import-db", "--dry-run"])) is False
    assert mod._needs_local_admin(parser.parse_args(["--rotate", "jwt"])) is True
    assert mod._needs_local_admin(parser.parse_args(["--prune", "jwt"])) is True
    assert mod._needs_local_admin(parser.parse_args(["--run-due"])) is True
    assert mod._needs_local_admin(parser.parse_args(["--import-db"])) is True


def test_local_admin_env_alone_does_not_authorize_and_child_env_is_stripped(monkeypatch):
    """仅有继承的环境变量不足以授权；plugin_runner 子进程 env 剥离标记。"""
    from src.kernel import security_audit as sa
    from src.kernel.gsb import provider as gsb_provider
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal

    monkeypatch.setattr(gsb_provider, "caller_domain", lambda: None)
    sa.set_local_admin_process(False)
    monkeypatch.setenv(sa.KEYRING_LOCAL_ADMIN_ENV, sa.KEYRING_LOCAL_ADMIN_VALUE)
    assert sa.keyring_local_admin_enabled() is False
    with pytest.raises(PermissionError):
        MgmtServiceLocal().save_security_keyring_raw("{}")

    from src.domains.mgmt.plugin_runner.adapters import _child_env
    monkeypatch.setenv(sa.KEYRING_LOCAL_ADMIN_ENV, sa.KEYRING_LOCAL_ADMIN_VALUE)
    assert sa.KEYRING_LOCAL_ADMIN_ENV not in _child_env({"INJECTED": "1"})
    assert _child_env({"INJECTED": "1"})["INJECTED"] == "1"



@pytest.mark.skipif(not hasattr(os, "fork"), reason="需要 POSIX fork")
def test_local_admin_process_capability_is_cleared_in_fork_child(monkeypatch):
    """CS8-02：fork 子进程必须清空本地运维能力，不能继承父进程授权。"""
    import select
    from src.kernel import security_audit as sa

    monkeypatch.setenv(sa.KEYRING_LOCAL_ADMIN_ENV, sa.KEYRING_LOCAL_ADMIN_VALUE)
    sa.set_local_admin_process(True)
    try:
        assert sa.keyring_local_admin_enabled() is True
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.write(w, b"1" if sa.keyring_local_admin_enabled() else b"0")
            finally:
                os._exit(0)
        os.close(w)
        try:
            readable, _, _ = select.select([r], [], [], 10)
            payload = os.read(r, 1) if readable else b""
        finally:
            os.close(r)
            os.waitpid(pid, 0)
        assert payload == b"0", "fork 子进程不应继承本地运维能力"
    finally:
        sa.set_local_admin_process(False)
