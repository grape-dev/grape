import logging
import os
import sqlite3
import sys
import threading

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.im import engine_wiring
from src.domains.runtime.im.engine_wiring import (
    get_active_installation,
    revoke_installation,
    sync_installation,
)

_FAIL_MARK = "via mgmt any-primitive"
_SCHEMA = """
CREATE TABLE grape_t_channel_installation (
    id TEXT PRIMARY KEY, channel_type TEXT, scope TEXT, owner_user_id TEXT,
    repo_key TEXT, config TEXT, status TEXT, legacy_app_id TEXT,
    app_secret TEXT, config_fingerprint TEXT, updated_at TEXT
)
"""


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    path = str(tmp_path / "inst.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    conn = sqlite3.connect(path)
    conn.execute(_SCHEMA)
    conn.commit()
    conn.close()
    import src.kernel.session_manager as _sm
    real_conn = sqlite3.connect(path, check_same_thread=False)
    lock = threading.Lock()

    class _PatchedDB:
        def execute(self, sql, params=None):
            return real_conn.execute(sql) if params is None else real_conn.execute(
                sql, tuple(params))

        def cursor(self):
            return real_conn.cursor()

        def commit(self):
            real_conn.commit()

    monkeypatch.setattr(_sm, "db", _PatchedDB())
    monkeypatch.setattr(_sm, "db_lock", lock)
    import src.kernel.domain_read as _dr
    monkeypatch.setattr(_dr, "mgmt_lib", lambda foreign_only=False: None)
    return path


def _seed_row(path, app_id="", secret=""):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, status, "
        "legacy_app_id, updated_at) "
        "VALUES ('i1', 'feishu', 'user', '101', '', '{}', 'active', ?, '2026-01-01')",
        (app_id or "",))
    conn.commit()
    conn.close()


class _DomainUnavailable(RuntimeError):
    pass


def _mock_registry(monkeypatch, *, own_dsn, dsn=""):
    from src.kernel import db_registry
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: own_dsn and d == "mgmt")
    monkeypatch.setattr(db_registry, "dsn_of", lambda d: dsn if d == "mgmt" else "")
    monkeypatch.setattr(db_registry, "current_domain", lambda: "runtime" if own_dsn else None)
    return db_registry


def test_single_db_read_via_any_primitive(db_env, monkeypatch, caplog):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env)
    with caplog.at_level(logging.WARNING):
        inst = get_active_installation("user", owner_user_id="101")
    assert inst and inst["installation_id"] == "i1"
    assert _records(caplog) == [], "单库拓扑不应告警"


def _records(caplog):
    return [r for r in caplog.records if _FAIL_MARK in r.getMessage()
            or "not in mgmt domain" in r.getMessage()]


def test_domain_unavailable_reads_fail_explicitly(db_env, monkeypatch, caplog):
    reg = _mock_registry(monkeypatch, own_dsn=True,
                         dsn="mysql://u:p@127.0.0.1:3306/grape_mgmt_db")

    import contextlib

    @contextlib.contextmanager
    def _raise_cursor(domain, write=False):
        raise _DomainUnavailable("mgmt DSN unreachable")
        yield

    monkeypatch.setattr(reg, "cursor", _raise_cursor)
    _seed_row(db_env)
    with caplog.at_level(logging.WARNING):
        inst = get_active_installation("user", owner_user_id="101")
    assert inst is None, "DomainUnavailable 必须显式失败，不得静默回落进程库读"


def test_domain_unavailable_writes_leave_no_orphan(db_env, monkeypatch, caplog):
    reg = _mock_registry(monkeypatch, own_dsn=True,
                         dsn="mysql://u:p@127.0.0.1:3306/grape_mgmt_db")

    import contextlib

    @contextlib.contextmanager
    def _raise_cursor(domain, write=False):
        raise _DomainUnavailable("mgmt DSN unreachable")
        yield

    monkeypatch.setattr(reg, "cursor", _raise_cursor)
    with caplog.at_level(logging.WARNING):
        ok = sync_installation("user", owner_user_id="101", app_id="cli_x",
                               app_secret="s3cret", channel_type="feishu")
    assert ok is False, "域不可解析时 sync 必须显式失败"
    n = sqlite3.connect(db_env).execute(
        "SELECT COUNT(*) FROM grape_t_channel_installation").fetchone()[0]
    assert n == 0, "失败路径不得在进程库留下孤儿安装行（静默串库证据）"


def test_sync_writes_via_any_and_merges_config(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    conn = sqlite3.connect(db_env)
    conn.execute("UPDATE grape_t_channel_installation SET config=? WHERE id='i1'",
                 ('{"app_id":"cli_x","telegram_offset":42}',))
    conn.commit()
    conn.close()
    ok = sync_installation("user", owner_user_id="101", app_id="cli_x",
                           app_secret="s3cret", channel_type="feishu",
                           extra_config={"baseurl": "https://t.example"})
    assert ok is True
    row = sqlite3.connect(db_env).execute(
        "SELECT config, status FROM grape_t_channel_installation WHERE id='i1'"
    ).fetchone()
    import json as _json
    cfg = _json.loads(row[0])
    assert cfg["app_secret"] == "s3cret", "显式传入的 secret 落库"
    assert cfg["telegram_offset"] == 42, "既有渠道键保留（合并而非重建）"
    assert cfg["baseurl"] == "https://t.example"
    assert row[1] == "active"


def test_revoke_marks_revoked_and_reports(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    ok = revoke_installation("user", owner_user_id="101", app_id="cli_x",
                             channel_type="feishu")
    assert ok is True
    status = sqlite3.connect(db_env).execute(
        "SELECT status FROM grape_t_channel_installation WHERE id='i1'").fetchone()[0]
    assert status == "revoked"
    ok2 = revoke_installation("user", owner_user_id="101", app_id="cli_x",
                              channel_type="feishu")
    assert ok2 is False


def test_revoke_covers_disabled_channels(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    conn = sqlite3.connect(db_env)
    conn.execute("UPDATE grape_t_channel_installation SET status='disabled' WHERE id='i1'")
    conn.commit()
    conn.close()
    ok = revoke_installation("user", owner_user_id="101", app_id="cli_x",
                             channel_type="feishu")
    assert ok is True, "disabled 渠道解绑必须成功（停用≠已解绑）"
    status = sqlite3.connect(db_env).execute(
        "SELECT status FROM grape_t_channel_installation WHERE id='i1'").fetchone()[0]
    assert status == "revoked"


def test_cross_write_failed_returns_false(db_env, monkeypatch, caplog):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    import src.kernel.domain_read as _dr

    class _FakeLib:
        pass

    monkeypatch.setattr(_dr, "mgmt_lib", lambda foreign_only=False: _FakeLib())
    import src.kernel.cross_write as _xw_mod
    monkeypatch.setattr(_xw_mod, "submit",
                        lambda *a, **k: {"status": "failed", "key": "x",
                                         "error": "mgmt down"})
    with caplog.at_level(logging.WARNING):
        ok = sync_installation("user", owner_user_id="101", app_id="cli_x",
                               app_secret="s3cret", channel_type="feishu")
    assert ok is False, "通道 failed 时 sync 必须返回 False（写入未落地）"
    assert any("FAILED" in r.getMessage() for r in caplog.records), "失败必须留痕"


def test_cross_write_payload_carries_no_secret(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    import src.kernel.domain_read as _dr

    class _FakeLib:
        pass

    monkeypatch.setattr(_dr, "mgmt_lib", lambda foreign_only=False: _FakeLib())
    captured = {}
    import src.kernel.cross_write as _xw_mod

    def _fake_submit(target, action, key, payload, apply_fn):
        captured["payload"] = payload
        apply_fn()
        return {"status": "applied", "key": key}

    monkeypatch.setattr(_xw_mod, "submit", _fake_submit)
    ok = sync_installation("user", owner_user_id="101", app_id="cli_x",
                           app_secret="s3cret", channel_type="feishu")
    assert ok is True
    cfg = captured["payload"].get("config") or {}
    assert "app_secret" not in cfg, "payload 不得携带明文凭证（C1/N-1）"
    assert "app_id" not in cfg, "app_id 即渠道 token（slack/tg/wechat）——不得入 config"
    assert "app_id" not in captured["payload"], "app_id 不得入 payload 顶层"
    for _k in ("bot_token", "app_token"):
        assert _k not in cfg, f"{_k} 是渠道凭据——不得入 payload"


def test_drain_replay_first_binding_aborts_without_half_row(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location(
        "xwrite_drain_test", "scripts/xwrite_drain.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(RuntimeError, match="no existing row"):
        mod._drain_installation_write({
            "channel_type": "feishu", "scope": "user", "app_id": "cli_new",
            "owner_user_id": "101", "repo_key": "", "key": "101",
            "config": {"app_id": "cli_new"}})
    n = sqlite3.connect(db_env).execute(
        "SELECT COUNT(*) FROM grape_t_channel_installation").fetchone()[0]
    assert n == 0, "重放不得留下无凭据的半截行"


def test_drain_replay_success_merges_stored_secret(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    conn = sqlite3.connect(db_env)
    conn.execute("UPDATE grape_t_channel_installation SET config=? WHERE id='i1'",
                 ('{"app_id":"cli_x","app_secret":"s3cret","telegram_offset":42}',))
    conn.commit()
    conn.close()
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("xwrite_drain_test2", "scripts/xwrite_drain.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._drain_installation_write({
        "channel_type": "feishu", "scope": "user", "app_fp": "fp",
        "owner_user_id": "101", "repo_key": "", "key": "101",
        "config": {"baseurl": "https://t.example"}})
    row = sqlite3.connect(db_env).execute(
        "SELECT config, status FROM grape_t_channel_installation WHERE id='i1'"
    ).fetchone()
    import json as _json
    cfg = _json.loads(row[0])
    assert cfg["app_secret"] == "s3cret", "库内 secret 保留（不被 payload 覆盖）"
    assert cfg["app_id"] == "cli_x", "app 定位保留"
    assert cfg["baseurl"] == "https://t.example", "payload 非敏感键叠加"
    assert row[1] == "active", "重放后行保持 active"


def test_drain_replay_revoke_no_row_returns_zero(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("xwrite_drain_test3", "scripts/xwrite_drain.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod._drain_installation_revoke({
        "channel_type": "feishu", "scope": "user", "app_fp": "fp", "key": "101"})
    assert res == {"revoked_rows": 0}


def test_drain_revoke_covers_disabled_via_non_revoked(db_env, monkeypatch):
    _mock_registry(monkeypatch, own_dsn=False)
    _seed_row(db_env, app_id="cli_x")
    conn = sqlite3.connect(db_env)
    conn.execute("UPDATE grape_t_channel_installation SET status='disabled', config=? WHERE id='i1'",
                 ('{"app_id":"cli_x","app_secret":"s3cret"}',))
    conn.commit()
    conn.close()
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("xwrite_drain_test4", "scripts/xwrite_drain.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod._drain_installation_revoke({
        "channel_type": "feishu", "scope": "user", "app_fp": "fp", "key": "101"})
    assert res == {"revoked_rows": 1}, "disabled 行必须被解绑补偿命中"


def test_no_grape_im_db_name_pinning_left():
    src = engine_wiring.__file__
    text = open(src, encoding="utf-8").read()
    assert "GRAPE_IM_DB_NAME" not in text, "钉库分支应已删除（Issue #4426 A1）"
    assert "_IM_DB_CONN" not in text, "IM 域库独立连接缓存应已删除（Issue #4426 A1）"


def test_no_self_written_topology_resolver_left():
    src = engine_wiring.__file__
    text = open(src, encoding="utf-8").read()
    assert "_installation_conn" not in text, \
        "自写 `uses_own_dsn ? db_pair : _connect` 回落应删除，统一走 mgmt _any 原语"
