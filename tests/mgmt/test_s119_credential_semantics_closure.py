import ast
import re

from src.kernel.session_manager import db, db_lock
import pytest
from src.kernel.session_manager import db, db_lock
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_SRC = _TEST_DIR.parent / "src"

_BOT_CRED_TYPES = {"bot_gitcode_token", "bot_github_token",
                   "gitcode_webhook_token", "github_webhook_token"}


def test_uc23_cred_type_namespace_isolation():
    offenders = []
    for py in sorted((_SRC).rglob("*.py")):
        if "test" in py.name:
            continue
        src = py.read_text(encoding="utf-8", errors="replace")
        if "grape_t_repo_credentials" in src and re.search(
                r"INSERT (OR REPLACE )?INTO grape_t_repo_credentials|UPDATE grape_t_repo_credentials", src):
            rel = str(py.relative_to(_SRC))
            if rel not in ("domains/mgmt/user/db.py", "domains/mgmt/admin/config_store.py", "api/db_setup.py",
                       "domains/mgmt/user/credentials_backfill_n1.py"):
                offenders.append(rel)
    assert not offenders, (
        f"grape_t_repo_credentials 出现新写入文件（须走 D90 契约评审：oauth_fill 行"
        f"禁占 bot 级 cred_type，独立命名如 oauth_token）: {offenders}"
    )


def test_uc23_file_fallback_hit_warns(tmp_path, monkeypatch, caplog):
    import logging
    import src.domains.mgmt.user.db as udb

    src = (_SRC / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
    m = re.search(r"def _cached_get_meta.*?(?=\ndef )", src, re.S)
    assert m and "FILE fallback" in m.group(0), "_cached_get_meta 缺文件 fallback 告警"

    monkeypatch.setattr(udb, "get_meta_value",
                        lambda k: "1" if k == "global_bot_token_migrated" else "")
    monkeypatch.setattr(udb, "_global_bot_cache", {})
    with caplog.at_level(logging.WARNING):
        val = udb._cached_get_meta("global_bot_gitcode_token",
                                   file_fallback_fn=lambda: "")
    monkeypatch.setattr(udb, "get_meta_value",
                        lambda k: "" if k.startswith("global_bot") else "")
    monkeypatch.setattr(udb, "_global_bot_cache", {})
    with caplog.at_level(logging.WARNING):
        val = udb._cached_get_meta("global_bot_gitcode_token",
                                   file_fallback_fn=lambda: "file_tok_123")
    assert val == "file_tok_123", "fallback 值应返回"
    assert any("FILE fallback" in m for m in caplog.messages), (
        f"文件 fallback 命中未告警（隐形第二权威源不可见）: {caplog.messages[:3]}"
    )


def test_uc23_path_a_failure_semantics(monkeypatch):
    from src import token_resolver as TR

    provider = TR.create_provider("gitcode")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_host_user_id", lambda rk: 0)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_value", lambda rk, ct: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_meta_value", lambda k: "")
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", sm.db)

    resolver = TR.TokenResolver(provider)
    result = resolver.resolve("gitcode:org/repo-a")
    assert result.token == "", "路径 A 三级全空必须返回空串（第 4 级被 host_user_id==0 短路）"
    assert result.level in ("", "user"), f"level 异常: {result.level}"


def test_uc23_chat_chain_converges(monkeypatch):
    d_src = (_SRC / "api" / "deps.py").read_text(encoding="utf-8")
    m = re.search(r"def get_user_token_for_repo\b.*?(?=\ndef )", d_src, re.S)
    assert m, "get_user_token_for_repo not found"
    assert "get_user_token_for(" in m.group(0), (
        "get_user_token_for_repo 未收敛到 get_user_token_for——取用面分叉，"
        "D90 OAuth/PAT 调序将只生效一条链"
    )
    tr_src = (_SRC / "token_resolver.py").read_text(encoding="utf-8")
    m_user = re.search(r"class UserToken.*?(?=\nclass |\Z)", tr_src, re.S)
    assert m_user and "fetch_user_token" in m_user.group(0), (
        "UserToken._fetch 未走 provider.fetch_user_token 端口"
    )
    m_prov = re.search(r"class GenericVcsProvider.*?def fetch_user_token\(self, username: str[^)]*\).*?(?=\n\nclass )", tr_src, re.S)
    assert m_prov, "GenericVcsProvider.fetch_user_token not found"
    assert "get_user_token_for(" in m_prov.group(0), (
        "provider.fetch_user_token 未收敛到 get_user_token_for——"
        "chat 链与 TokenResolver 链刷新/顺序将分叉，D90 调序无法一次生效"
    )


def test_n2_1_cred_type_whitelist_rejects_pat_form():
    from src.domains.mgmt.user.db import add_managed_repo
    rk = "gitcode:n2pat/repo"
    with db_lock:
        db.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
        db.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
        db.commit()
    try:
        assert add_managed_repo(rk, "n2pat", "repo") is True
        with db_lock:
            _n_before = db.execute(
                "SELECT COUNT(*) FROM grape_t_repo_credentials WHERE repo_key=?", (rk,)).fetchone()[0]
        with pytest.raises(ValueError, match="cred_type 越界"):
            add_managed_repo(rk, "n2pat", "repo", gitee_pat="pat_should_be_rejected")
        with db_lock:
            _n_after = db.execute(
                "SELECT COUNT(*) FROM grape_t_repo_credentials WHERE repo_key=?", (rk,)).fetchone()[0]
            _pat_rows = db.execute(
                "SELECT COUNT(*) FROM grape_t_repo_credentials WHERE cred_type LIKE '%\\_pat' ESCAPE '\\'").fetchone()[0]
        assert _pat_rows == 0, "*_pat 形态行落库（守卫失效）"
        assert _n_after >= _n_before
    finally:
        with db_lock:
            db.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()
