"""011 迁移的未登记表列扫描回归。

MANIFEST/JSON_MANIFEST 是手工清单：清单外的表列若仍存历史信封，dry-run 不能报「0 遗留」。
覆盖未登记命中闸门、显式接受/跳过开关、清单表未登记列、备份/内部表排除与无命中路径。
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import pathlib
import sqlite3

import pytest

from src.kernel import security_config as sc
import src.domains.mgmt.auth.credential_crypto as cc

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
JWT_SECRET = "j" * 64
REAL_KEY_B64 = base64.b64encode(b"k" * 32).decode()

_DERIVED = "derived:AAAA:BBBB"
_DERIVED_V = "derived-12345678:AAAA:BBBB"
_HKDF2 = "hkdf2-12345678:CCCC:DDDD"
_DEV = "dev:EEEE:FFFF"
_ENC_DERIVED = "enc:v1:derived-12345678:GGGG:HHHH"
_ENC_DEV = "enc:v1:dev:IIII:JJJJ"


def _reset_ring(monkeypatch):
    monkeypatch.setattr(cc, "_loaded", False)
    monkeypatch.setattr(cc, "_current_key_id", "")
    monkeypatch.setattr(cc, "_keys", {})
    monkeypatch.setattr(cc, "_last_ordered", [])
    monkeypatch.setattr(cc, "_last_invalid", [])
    monkeypatch.setattr(cc, "_legacy_warned", False)
    monkeypatch.setattr(cc, "_forbid_derived_warned", False)


@pytest.fixture(autouse=True)
def _isolated_credential_config(monkeypatch, tmp_path):
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                 "DEVOPS_DB_HOST", "DEVOPS_DB_PATH", "DEVOPS_DB_BACKEND",
                 "GRAPE_HOST_ENV", "GRAPE_ALLOW_DEV_ENVELOPE",
                 "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY", "JWT_SECRET", "ADMIN_JWT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sc, "_config", None)
    monkeypatch.setattr(sc, "_DB_BACKEND_CONFIG_PATH", str(tmp_path / "no-db-backend.json"))
    monkeypatch.setattr(sc, "_load", lambda: {"credential_keys": f"k1:{REAL_KEY_B64}"})
    _reset_ring(monkeypatch)
    yield
    _reset_ring(monkeypatch)


def _migration_module():
    path = _REPO_ROOT / "scripts/migrations/011_rewrap_derived_credential_envelopes.py"
    spec = importlib.util.spec_from_file_location("mig011_unlisted_scan", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_migration(monkeypatch, conn, *argv):
    mod = _migration_module()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn)
    monkeypatch.setenv("DEVOPS_DB_PATH", "sqlite::memory:")
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    return mod.main(list(argv))


def _seal(key: bytes, kid: str, plain: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import secrets

    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, plain.encode(), None)
    return (f"{kid}:{base64.b64encode(nonce).decode()}:"
            f"{base64.b64encode(ct).decode()}")


def test_unknown_table_envelopes_block_dry_run_and_report_sites_without_values(
        monkeypatch, capsys):
    """未知表含派生/hkdf2/dev/enc:v1/JSON 内嵌信封：exit 2，只报 table.column=count。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rogue_vault "
                 "(id INTEGER PRIMARY KEY, token TEXT, payload TEXT)")
    tokens = [_DERIVED, _DERIVED_V, _HKDF2, _DEV, _ENC_DERIVED,
              "dev: mode", "https://dev:pass@host"]
    conn.executemany("INSERT INTO rogue_vault (token) VALUES (?)", [(v,) for v in tokens])
    conn.execute("INSERT INTO rogue_vault (payload) VALUES (?)",
                 (json.dumps({"a_enc": _DERIVED_V, "b_enc": _ENC_DEV,
                              "plain": "not-envelope"}),))
    conn.execute("INSERT INTO rogue_vault (payload) VALUES (?)",
                 (json.dumps({"x": "a:b:c"}),))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 2
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "rogue_vault.token=5" in captured.out, captured.out
    assert "rogue_vault.payload=2" in captured.out, captured.out
    assert "未登记表列仍含疑似历史信封" in captured.err, captured.err
    assert "rogue_vault.token=5" in captured.err, captured.err
    for secret in ("AAAA:BBBB", "hkdf2-12345678", "enc:v1:", "dev:EEEE", "GGGG:HHHH"):
        assert secret not in combined, secret
    assert "命中派生/dev 信封" not in captured.out, captured.out


def test_accept_unlisted_continues_apply_and_keeps_unlisted_untouched(monkeypatch, capsys):
    """--accept-unlisted 允许继续；apply 只重封 MANIFEST 列，未登记列原样保留。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials "
                 "(id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.execute("CREATE TABLE rogue_vault (id INTEGER PRIMARY KEY, token TEXT)")
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    env = _seal(legacy, "derived-" + legacy.hex()[:8], '{"pat":"p1"}')
    conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (1, ?)", (env,))
    conn.execute("INSERT INTO rogue_vault (id, token) VALUES (1, ?)", (_ENC_DEV,))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 2
    captured = capsys.readouterr()
    assert "rogue_vault.token=1" in (captured.out + captured.err)
    assert conn.execute(
        "SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0] == env

    assert _run_migration(monkeypatch, conn, "--dry-run", "--accept-unlisted") == 0
    out = capsys.readouterr().out
    assert "rogue_vault.token=1" in out
    assert "--accept-unlisted：未登记命中已显式接受" in out
    assert "命中派生/dev 信封 1 个；可重封 1 个" in out, out
    assert conn.execute(
        "SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0] == env

    assert _run_migration(monkeypatch, conn, "--apply", "--accept-unlisted") == 0
    out = capsys.readouterr().out
    assert "已重封 1 条" in out and "自检通过（MANIFEST 范围）" in out, out
    assert "未登记表列仍有 1 处疑似历史信封" in out
    row = conn.execute(
        "SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]
    assert row.startswith("k1:"), row
    rogue = conn.execute("SELECT token FROM rogue_vault WHERE id=1").fetchone()[0]
    assert rogue == _ENC_DEV, "未登记列不在 MANIFEST 内，apply 不得改写"

    assert _run_migration(monkeypatch, conn, "--apply", "--accept-unlisted") == 0
    out = capsys.readouterr().out
    assert "MANIFEST 范围无需变更" in out, out


def test_no_scan_unlisted_flag_skips_gate(monkeypatch, capsys):
    """--no-scan-unlisted 跳过未登记闸门，保留原有 dry-run 行为。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rogue_vault (id INTEGER PRIMARY KEY, token TEXT)")
    conn.execute("INSERT INTO rogue_vault (token) VALUES (?)", (_DERIVED_V,))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 2
    capsys.readouterr()

    assert _run_migration(monkeypatch, conn, "--dry-run", "--no-scan-unlisted") == 0
    out = capsys.readouterr().out
    assert "--no-scan-unlisted 已跳过" in out
    assert "rogue_vault" not in out
    assert "命中派生/dev 信封 0 个" in out
    assert "dry-run 结束" in out


def test_manifest_table_unlisted_column_is_scanned(monkeypatch, capsys):
    """MANIFEST 表里未登记的列同样进入扫描；已登记列不重复报未登记。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials "
                 "(id INTEGER PRIMARY KEY, config_json TEXT, note TEXT)")
    conn.execute("INSERT INTO user_credentials (id, config_json, note) VALUES (1, ?, ?)",
                 (json.dumps({"pat": "plain"}), _DERIVED_V))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 2
    captured = capsys.readouterr()
    assert "user_credentials.note=1" in captured.out, captured.out
    assert "user_credentials.config_json=" not in captured.out, captured.out
    assert "未登记表列仍含疑似历史信封" in captured.err
    assert "命中派生/dev 信封" not in captured.out


def test_backup_and_internal_tables_are_not_scanned(monkeypatch, capsys):
    """备份表与内部表即使含信封形态也不参与未登记扫描。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_rewrap_011_bak_20261219T000000Z_1 "
                 "(table_name TEXT, old_value TEXT)")
    conn.execute("INSERT INTO grape_t_rewrap_011_bak_20261219T000000Z_1 "
                 "(table_name, old_value) VALUES (?, ?)",
                 ("user_credentials", _DERIVED_V))
    # 旧版本/演练备份表前缀同样应被排除，不能被当成未登记业务列
    conn.execute("CREATE TABLE grape_rewrap_011_bak_20261219t095520z "
                 "(table_name TEXT, column_name TEXT, old_value TEXT, new_value TEXT)")
    conn.execute("INSERT INTO grape_rewrap_011_bak_20261219t095520z "
                 "(table_name, column_name, old_value, new_value) VALUES (?, ?, ?, ?)",
                 ("user_credentials", "config_json", _DERIVED_V, _DEV))
    conn.execute("CREATE TABLE grape_t_schema_migrations "
                 "(version TEXT, name TEXT, checksum TEXT)")
    conn.execute("INSERT INTO grape_t_schema_migrations VALUES (?, ?, ?)",
                 ("202612190001", _DERIVED, _DEV))
    conn.execute("CREATE TABLE rogue_plain (id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO rogue_plain (note) VALUES (?)", ("a:b:c",))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "覆盖 1 个基表" in out and "扫描 1 个未登记文本/JSON 列" in out, out
    assert "疑似历史信封命中 0 处" in out, out
    assert "grape_rewrap_011_bak" not in out
    assert "grape_t_rewrap_011_bak" not in out
    assert "grape_t_schema_migrations" not in out
    assert "dry-run 结束" in out


def test_no_unlisted_hits_keep_exit_zero_with_scan_evidence(monkeypatch, capsys):
    """未登记列只有普通文本/JSON：不误报、不改退出码，并在 dry-run 里给出扫描证据。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE note_store "
                 "(id INTEGER PRIMARY KEY, note TEXT, data_json TEXT)")
    conn.execute("INSERT INTO note_store (note, data_json) VALUES (?, ?)",
                 ("a:b:c", json.dumps({"provider": "gitcode", "note": "dev-server"})))
    conn.execute("INSERT INTO note_store (note, data_json) VALUES (?, ?)",
                 ("https://dev:pass@host", json.dumps({"x": "derived-from"})))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "疑似历史信封命中 0 处" in out, out
    assert "note_store." not in out, out
    assert "dry-run 结束" in out


def test_unlisted_scan_failure_blocks_instead_of_reporting_clean(monkeypatch, capsys):
    """扫描本身失败（元数据/查询异常）不得降级成「0 命中」放行。"""
    mod = _migration_module()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", sqlite3.connect(":memory:"))
    monkeypatch.setenv("DEVOPS_DB_PATH", "sqlite::memory:")
    monkeypatch.setattr(mod, "_scan_unlisted",
                        lambda _conn: (_ for _ in ()).throw(RuntimeError("metadata denied")))

    assert mod.main(["--dry-run"]) == 2
    err = capsys.readouterr().err
    assert "未登记表列扫描失败" in err and "metadata denied" in err, err


def test_no_scan_unlisted_final_summary_does_not_claim_full_clean(monkeypatch, capsys):
    """R-12：跳过未登记扫描后，末行不得声称完全“自检通过”。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rogue_vault (id INTEGER PRIMARY KEY, token TEXT)")
    conn.execute("INSERT INTO rogue_vault (token) VALUES (?)", (_DERIVED_V,))
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (1, ?)",
                 (_seal(legacy, "derived-" + legacy.hex()[:8], '{"pat":"p1"}'),))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--apply", "--no-scan-unlisted") == 0
    out = capsys.readouterr().out
    assert "已重封 1 条" in out, out
    assert "覆盖未证明" in out and "自检通过" not in out, out
    row = conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]
    assert row.startswith("k1:"), row
    rogue = conn.execute("SELECT token FROM rogue_vault WHERE id=1").fetchone()[0]
    assert rogue == _DERIVED_V, "跳过扫描时不得改写未登记列"

    # 已无 ready 的第二次运行：无变更汇总同样限定 MANIFEST 范围
    assert _run_migration(monkeypatch, conn, "--apply", "--no-scan-unlisted") == 0
    out = capsys.readouterr().out
    assert "覆盖未证明" in out and "自检通过" not in out, out


def test_db_connection_failure_exits_2(monkeypatch, capsys):
    """R-16：DB 驱动/连接初始化失败归入退出 2，不裸 traceback 退出 1。"""
    mod = _migration_module()
    monkeypatch.setattr(
        mod, "_db_connection",
        lambda: (None, "数据库连接初始化失败（依赖/连接错误）：RuntimeError: no driver"))
    assert mod.main(["--dry-run"]) == 2
    err = capsys.readouterr().err
    assert "数据库连接初始化失败" in err and "no driver" in err, err


def test_topology_db_error_exits_2(monkeypatch, capsys):
    """R-16：拓扑/元数据查询的 DB 异常同样映射退出 2。"""
    mod = _migration_module()
    monkeypatch.setattr(mod, "_db_connection", lambda: (object(), ""))
    monkeypatch.setattr(mod, "_probe_mysql_topology",
                        lambda _conn: (_ for _ in ()).throw(RuntimeError("db down")))
    assert mod.main(["--dry-run"]) == 2
    err = capsys.readouterr().err
    assert "数据库拓扑/连接检查失败" in err and "db down" in err, err


def test_apply_batch_size_streams_backup_and_is_idempotent(monkeypatch, capsys):
    """--batch-size 分批备份+更新：多值分多批提交，备份完整，重跑幂等。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    envs = [_seal(legacy, "derived-" + legacy.hex()[:8], json.dumps({"pat": f"p{i}"}))
            for i in range(3)]
    conn.executemany("INSERT INTO user_credentials (id, config_json) VALUES (?, ?)",
                     [(i + 1, env) for i, env in enumerate(envs)])
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--apply", "--batch-size", "1") == 0
    out = capsys.readouterr().out
    assert "进度" in out, out
    assert "已重封 3 条" in out and "自检通过" in out, out
    rows = [r[0] for r in conn.execute("SELECT config_json FROM user_credentials ORDER BY id")]
    assert all(r.startswith("k1:") for r in rows), rows
    baks = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_rewrap_011_bak_%'")]
    assert len(baks) == 1
    assert conn.execute(f"SELECT COUNT(*) FROM {baks[0]}").fetchone()[0] == 3

    # 幂等重跑：没有可迁移项，不新建备份表
    assert _run_migration(monkeypatch, conn, "--apply", "--batch-size", "1") == 0
    out2 = capsys.readouterr().out
    assert "无需变更" in out2 or "MANIFEST 范围无需变更" in out2, out2
    baks2 = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_rewrap_011_bak_%'")]
    assert len(baks2) == 1

def test_apply_keyed_by_primary_key_backup_row_pk_and_duplicate_values(
        monkeypatch, capsys):
    """大表优化：有单列主键时 UPDATE 按主键定位，不走旧值全表扫描；备份存 row_pk。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks "
                 "(id INTEGER PRIMARY KEY, env_extra TEXT, payload TEXT)")
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    env = "enc:v1:" + _seal(legacy, "derived-" + legacy.hex()[:8],
                            '{"token":"t"}')
    # 两行重复旧密文（都应按主键命中）+ 多行普通 env 模拟大表
    conn.executemany(
        "INSERT INTO agent_tasks (id, env_extra, payload) VALUES (?, ?, ?)",
        [(1, env, "x"), (2, env, "y")] +
        [(i, f"plain-{i}", "z") for i in range(3, 25)])
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--apply", "--batch-size", "1",
                          "--no-scan-unlisted") == 0
    out = capsys.readouterr().out
    assert "已重封 2 条" in out, out
    rows = [r[0] for r in conn.execute(
        "SELECT env_extra FROM agent_tasks ORDER BY id")]
    assert all(r.startswith("enc:v1:k1:") for r in rows[:2])
    assert rows[2:] == [f"plain-{i}" for i in range(3, 25)]

    baks = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name LIKE 'grape_t_rewrap_011_bak_%'")]
    assert len(baks) == 1
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({baks[0]})")]
    assert "row_pk" in cols, cols
    bak_rows = conn.execute(
        f"SELECT row_pk FROM {baks[0]} ORDER BY row_pk").fetchall()
    assert bak_rows == [("1",), ("2",)], bak_rows

    # --rollback 按 row_pk 主键恢复回旧密文
    assert _run_migration(monkeypatch, conn, "--rollback", baks[0],
                          "--batch-size", "1") == 0
    out_rb = capsys.readouterr().out
    assert "已按备份表" in out_rb and "恢复 2 条" in out_rb, out_rb
    restored = [r[0] for r in conn.execute(
        "SELECT env_extra FROM agent_tasks ORDER BY id")]
    assert restored[0] == env and restored[1] == env, restored[:2]


def test_apply_without_single_pk_falls_back_to_value_match(monkeypatch, capsys):
    """无单列主键的表保留旧值匹配回退，功能不回退（备份 row_pk 为空）。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (config_json TEXT)")
    legacy = hashlib.sha256(JWT_SECRET.encode()).digest()
    env = _seal(legacy, "derived-" + legacy.hex()[:8], '{"pat":"p1"}')
    conn.execute("INSERT INTO user_credentials (config_json) VALUES (?)", (env,))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--apply", "--no-scan-unlisted") == 0
    row = conn.execute("SELECT config_json FROM user_credentials").fetchone()[0]
    assert row.startswith("k1:"), row
    baks = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name LIKE 'grape_t_rewrap_011_bak_%'")]
    assert len(baks) == 1
    assert conn.execute(f"SELECT row_pk FROM {baks[0]}").fetchone()[0] is None

def test_rollback_old_backup_without_row_pk_falls_back_and_bad_table_rejected(
        monkeypatch, capsys):
    """旧版备份表无 row_pk 时按值匹配回退；非法/缺失备份表返回 2。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.execute("INSERT INTO user_credentials (id, config_json) VALUES (1, ?)",
                 ("k1:new-nonce:new-ct",))
    bak = "grape_t_rewrap_011_bak_20261220T000000Z_1"
    conn.execute(f"CREATE TABLE {bak} (table_name TEXT, column_name TEXT, "
                 "old_value TEXT, new_value TEXT, backed_up_at TEXT)")
    conn.execute(f"INSERT INTO {bak} VALUES (?, ?, ?, ?, ?)",
                 ("user_credentials", "config_json",
                  "derived-12345678:old-nonce:old-ct", "k1:new-nonce:new-ct",
                  "2026-12-20T00:00:00Z"))
    conn.commit()

    assert _run_migration(monkeypatch, conn, "--rollback", bak) == 0
    row = conn.execute("SELECT config_json FROM user_credentials WHERE id=1").fetchone()[0]
    assert row == "derived-12345678:old-nonce:old-ct", row

    assert _run_migration(monkeypatch, conn, "--rollback", "bad_table") == 2
    err = capsys.readouterr().err
    assert "--rollback 表名必须为" in err, err
    assert _run_migration(monkeypatch, conn, "--rollback",
                          "grape_t_rewrap_011_bak_missing") == 2


def test_rollback_rejects_incomplete_unsafe_backup_and_conflicting_flags(
        monkeypatch, capsys):
    """CS8-02：备份表缺列、含非受管表列、与 apply/dry-run 互斥均返回 2。"""
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, config_json TEXT)")
    conn.commit()
    # 缺 row_pk 是旧格式兼容，但缺 old_value 必须拒绝
    bak_missing = "grape_t_rewrap_011_bak_20261220T000001Z_1"
    conn.execute(f"CREATE TABLE {bak_missing} (table_name TEXT, column_name TEXT, "
                 "new_value TEXT, backed_up_at TEXT)")
    conn.commit()
    assert _run_migration(monkeypatch, conn, "--rollback", bak_missing) == 2
    assert "结构不完整" in capsys.readouterr().err

    bak_unsafe = "grape_t_rewrap_011_bak_20261220T000002Z_1"
    conn.execute(f"CREATE TABLE {bak_unsafe} (table_name TEXT, column_name TEXT, "
                 "row_pk TEXT, old_value TEXT, new_value TEXT, backed_up_at TEXT)")
    conn.execute(f"INSERT INTO {bak_unsafe} VALUES (?,?,?,?,?,?)",
                 ("not_managed", "secret_column", "1", "old", "new", "now"))
    conn.commit()
    assert _run_migration(monkeypatch, conn, "--rollback", bak_unsafe) == 2
    assert "非受管表列" in capsys.readouterr().err

    # 互斥校验在连接前返回 2
    assert _run_migration(monkeypatch, conn, "--rollback", bak_unsafe, "--apply") == 2
    assert "不能与 --apply/--dry-run" in capsys.readouterr().err
    assert _run_migration(monkeypatch, conn, "--rollback", bak_unsafe, "--dry-run") == 2
    assert "不能与 --apply/--dry-run" in capsys.readouterr().err
