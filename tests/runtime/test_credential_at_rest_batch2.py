"""2026-12-19 批次 2：退役列清理 + 会话令牌加密（#5 家族收口）回归锁。

覆盖：
- T1 scrub_retired_plaintext_credentials：清空非空值、幂等、dry-run 不写
- T2 encrypt_session_repo_tokens：明文就地加密、密文跳过、解密回环、幂等
- T3 写侧 _enc_session_token：非空→密文，空串直通
- T4 读侧 _decrypt_session_token：明文直通 / 密文解密 / 坏信封→空串
"""
from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture()
def rt_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    conn.execute(
        "CREATE TABLE user_accounts (id TEXT PRIMARY KEY, gitcode_api_token TEXT DEFAULT '',"
        " github_api_token TEXT DEFAULT '')")
    conn.execute(
        "CREATE TABLE devops_agent_session (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    from src.kernel import session_manager

    monkeypatch.setattr(session_manager, "db", conn, raising=False)
    try:
        yield conn
    finally:
        conn.close()


# ===== T1 退役列清理 =====

def test_scrub_clears_retired_columns_and_is_idempotent(monkeypatch, rt_db):
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    rt_db.execute("INSERT INTO agent_tasks (id, repo_gitcode_token) VALUES ('t1','tok-a'),('t2','tok-b')")
    rt_db.execute("INSERT INTO user_accounts (id, gitcode_api_token, github_api_token) "
                  "VALUES ('u1','pat-1','gh-1')")
    rt_db.commit()

    rep = scrub(dry_run=True)
    assert rep["per_target"]["agent_tasks.repo_gitcode_token"] == 2
    assert rt_db.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_gitcode_token!=''").fetchone()[0] == 2

    rep = scrub()
    assert rep["scrubbed"] == 2
    # 死表一行不动（本迁移不写死表）
    assert rt_db.execute("SELECT gitcode_api_token FROM user_accounts WHERE id='u1'").fetchone()[0] == "pat-1"
    assert rt_db.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_gitcode_token!=''").fetchone()[0] == 0

    rep2 = scrub()
    assert rep2["scrubbed"] == 0


def test_scrub_uses_keyset_batches(monkeypatch, rt_db):
    from src.domains.runtime.migrations import (
        scrub_retired_plaintext_credentials as mod,
    )

    monkeypatch.setattr(mod, "SCRUB_BATCH_SIZE", 2)
    rt_db.execute(
        "INSERT INTO agent_tasks (id, repo_gitcode_token) VALUES "
        "('t1','a'),('t2','b'),('t3','c'),('t4','d'),('t5','e')"
    )
    rt_db.commit()
    rep = mod.scrub_retired_plaintext_credentials()
    assert rep["scrubbed"] == 5
    assert rep["batches"] == 3
    assert rt_db.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE repo_gitcode_token != ''"
    ).fetchone()[0] == 0


def test_scrub_reports_missing_targets(monkeypatch, rt_db):
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    rt_db.execute("DROP TABLE agent_tasks")
    rep = scrub()
    assert "agent_tasks.repo_gitcode_token" in rep["missing"]


def test_dead_table_retirement_is_dry_run_by_default(monkeypatch, rt_db):
    from src.domains.mgmt.migrations.dead_table_retirement import drop_dead_tables

    rep = drop_dead_tables(True)
    # 本测试库无这两张表：只报告存在性，不报错
    assert rep["dry_run"] is True and rep["dropped"] == []


# ===== T2 会话令牌加密迁移 =====

def test_encrypt_session_tokens_roundtrip_and_idempotent(monkeypatch, rt_db):
    from src.domains.mgmt.auth.credential_crypto import decrypt, is_ciphertext
    from src.domains.runtime.migrations.encrypt_session_repo_tokens import (
        encrypt_session_repo_tokens,
    )

    monkeypatch.setenv("JWT_SECRET", "z" * 40)
    rt_db.execute("INSERT INTO devops_agent_session (id, repo_gitcode_token) VALUES ('s1','plain-tok')")
    rt_db.execute("INSERT INTO devops_agent_session (id, repo_gitcode_token) VALUES ('s2','')")
    rt_db.commit()

    rep = encrypt_session_repo_tokens(dry_run=True)
    assert rep["scanned"] == 1 and rep["encrypted"] == 0

    rep = encrypt_session_repo_tokens()
    assert rep["encrypted"] == 1
    raw = rt_db.execute("SELECT repo_gitcode_token FROM devops_agent_session WHERE id='s1'").fetchone()[0]
    assert is_ciphertext(raw) and decrypt(raw) == "plain-tok"

    rep = encrypt_session_repo_tokens()
    assert rep["encrypted"] == 0 and rep["skipped"] == 1


# ===== T3/T4 读写接缝 =====

def test_enc_session_token_encrypts_and_passes_empty(monkeypatch):
    from src.domains.mgmt.auth.credential_crypto import decrypt, is_ciphertext
    from src.domains.runtime import public as rt_public

    monkeypatch.setenv("JWT_SECRET", "w" * 40)
    assert rt_public._enc_session_token("") == ""
    enc = rt_public._enc_session_token("tok-abc")
    assert is_ciphertext(enc) and decrypt(enc) == "tok-abc"


def test_decrypt_session_token_handles_plain_cipher_and_garbage(monkeypatch):
    from src.domains.mgmt.auth.credential_crypto import encrypt
    from src.domains.runtime.im.vod_handler_async import _decrypt_session_token

    monkeypatch.setenv("JWT_SECRET", "v" * 40)
    assert _decrypt_session_token("") == ""
    assert _decrypt_session_token(None) == ""
    assert _decrypt_session_token("plain-tok") == "plain-tok"
    assert _decrypt_session_token(encrypt("secret-tok")) == "secret-tok"
    # 坏信封 / 未知 kid：按空串（回落运行时现取），绝不把密文当 token
    assert _decrypt_session_token("no-such-kid:AAAA:BBBB") == ""

# ===== 2026-12-19 第三轮复核：清理迁移失败语义 / 会话 token fail-closed =====

def test_scrub_migration_is_runtime_owned():
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import MIGRATION

    assert MIGRATION["domains"] == ("runtime",), "agent_tasks 归 runtime，不得在 mgmt 视图上假成功"


def test_scrub_propagates_update_error_instead_of_stamping(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks_base (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    conn.execute("INSERT INTO agent_tasks_base (id, repo_gitcode_token) VALUES ('t1','tok')")
    conn.execute("CREATE VIEW agent_tasks AS SELECT id, repo_gitcode_token FROM agent_tasks_base")
    conn.commit()
    from src.kernel import session_manager
    monkeypatch.setattr(session_manager, "db", conn, raising=False)
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    with pytest.raises(sqlite3.OperationalError):
        scrub()
    assert conn.execute("SELECT repo_gitcode_token FROM agent_tasks_base WHERE id='t1'").fetchone()[0] == "tok"


def test_enc_session_token_fails_closed_when_encrypt_unavailable(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    from src.domains.runtime import public as rt_public

    def _boom(value):
        raise RuntimeError("key ring unavailable")

    monkeypatch.setattr(mgmt_public, "repo_secret_encrypt", _boom)
    assert rt_public._enc_session_token("tok-abc") == "", "加密失败不得回落明文落库"

def test_scrub_and_session_probe_propagate_non_missing_db_error(monkeypatch):
    """探测遇到锁超时/连接错误不得伪装成「表不存在」后盖章。"""
    from contextlib import nullcontext
    import src.kernel.session_manager as sm
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )
    from src.domains.runtime.migrations.encrypt_session_repo_tokens import (
        encrypt_session_repo_tokens,
    )
    from src.domains.mgmt.migrations.dead_table_retirement import drop_dead_tables

    class _Cur:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr(sm, "db", _Db())
    monkeypatch.setattr(sm, "db_lock", nullcontext())
    with pytest.raises(sqlite3.OperationalError):
        scrub()
    with pytest.raises(sqlite3.OperationalError):
        encrypt_session_repo_tokens()
    with pytest.raises(sqlite3.OperationalError):
        drop_dead_tables(True)


def test_dead_table_retirement_backup_before_drop_and_audit(monkeypatch, tmp_path):
    """CS8-02：DROP 前必须落 JSON 备份；成功路径写审计且 detail 不含凭据值。"""
    from contextlib import contextmanager
    import json
    import src.kernel.db_registry as reg
    import src.api.db_setup as db_setup
    import src.domains.mgmt.auth.audit as audit_mod
    from src.domains.mgmt.migrations.dead_table_retirement import drop_dead_tables

    events = []

    class _Cur:
        description = [("id",), ("token",)]
        def execute(self, sql, params=None):
            self._sql = sql
            if sql.strip().startswith("SELECT * FROM repo_platform_tokens"):
                raise sqlite3.OperationalError("no such table: repo_platform_tokens")
            return self
        def fetchall(self):
            return [(1, "P-SECRET-1"), (2, "P-SECRET-2")]

    @contextmanager
    def _tx(_domain):
        yield _Cur()

    def _ddl(c, ddl, **kw):
        table = ddl.split()[-1]
        backup = tmp_path / f"dead-table-{table}"
        assert any(f.name.startswith(backup.name) for f in tmp_path.iterdir()), \
            "DROP 执行前备份文件必须已落盘"
        events.append(("drop", table))
        return True

    monkeypatch.setattr(reg, "transaction_for", _tx)
    monkeypatch.setattr(db_setup, "_destructive_ddl", _ddl)
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda ev, **kw: events.append((ev, kw)))
    rep = drop_dead_tables(False, operator_id=9, backup_dir=str(tmp_path))
    assert rep["dropped"] == ["user_accounts"]
    assert not rep["error"]
    files = list(tmp_path.iterdir())
    assert files
    raw = files[0].read_text(encoding="utf-8")
    assert "P-SECRET-2" not in raw, "备份文件不得出现凭据明文"
    assert (files[0].stat().st_mode & 0o777) == 0o600
    from src.domains.mgmt.migrations.dead_table_retirement import read_table_backup
    restored = read_table_backup(str(files[0]))
    assert restored["rows"][0]["token"] == "P-SECRET-1"
    audit = [x for x in events if isinstance(x, tuple) and x[0] == "dead_table_retirement"]
    assert audit and "P-SECRET-1" not in str(audit[0][1])


def test_dead_table_retirement_backup_failure_refuses_drop(monkeypatch, tmp_path):
    """CS8-02：备份失败必须拒绝 DROP，并写失败审计。"""
    from contextlib import contextmanager
    import src.kernel.db_registry as reg
    import src.api.db_setup as db_setup
    import src.domains.mgmt.auth.audit as audit_mod
    import src.domains.mgmt.migrations.dead_table_retirement as mod

    events = []

    class _Cur:
        description = [("id",)]
        def execute(self, sql, params=None):
            return self
        def fetchall(self):
            return [(1,)]

    @contextmanager
    def _tx(_domain):
        yield _Cur()

    def _boom(path, table, cols, rows):
        raise OSError("disk full")

    monkeypatch.setattr(reg, "transaction_for", _tx)
    monkeypatch.setattr(mod, "_export_table", _boom)
    monkeypatch.setattr(db_setup, "_destructive_ddl",
                        lambda *a, **k: events.append("drop-called") or True)
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda ev, **kw: events.append((ev, kw)))
    rep = mod.drop_dead_tables(False, backup_dir=str(tmp_path))
    assert rep["dropped"] == []
    assert "backup_failed" in rep["error"]
    assert "drop-called" not in events
    assert any(isinstance(x, tuple) and x[0] == "dead_table_retirement"
               and "backup_failed" in str(x[1]) for x in events)


def test_dead_table_backup_plaintext_fallback_and_legacy_read(monkeypatch, tmp_path):
    """CS3-08: encrypt 明文回落时仍可读回；旧版明文 JSON 备份也可读；不改已有目录权限。"""
    import json
    import os
    import src.domains.mgmt.auth.credential_crypto as cc
    import src.domains.mgmt.migrations.dead_table_retirement as mod

    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)
    raw = json.dumps({"table": "user_accounts", "columns": ["id"],
                      "rows": [{"id": 1}]}, ensure_ascii=False)
    monkeypatch.setattr(cc, "encrypt", lambda s: s)
    monkeypatch.setattr(cc, "is_ciphertext", lambda s: False)
    path = shared / "backup.json"
    mod._export_table(str(path), "user_accounts", ["id"], [(1,)])
    assert mod.read_table_backup(str(path))["rows"] == [{"id": 1}]
    assert (os.stat(shared).st_mode & 0o777) == 0o755, "不得改既有目录权限"
    assert (os.stat(path).st_mode & 0o777) == 0o600
    legacy = shared / "legacy-plain.json"
    legacy.write_text(raw, encoding="utf-8")
    assert mod.read_table_backup(str(legacy))["rows"][0]["id"] == 1
