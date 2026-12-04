"""Issue #5374 C1：`managed_repos.webhook_secret` 信封加密落库 + 读侧明文兼容。

锁定四件事：
  A. 三个写点（add_managed_repo / set_managed_repo_webhook_secret / 全局换发）只落密文；
  B. 存量明文行零迁移可读（无冒号即明文，`token_urlsafe` 字符集不含冒号）；
  C. 解密失败（缺 kid / 坏信封）fail-closed 为空，绝不把密文交给 HMAC；
  D. 六个读点（含 runtime 验签真正用的契约）返回同一明文。

跑在真实 sqlite（conftest 的 test_sessions.db）上，不依赖部署库。
"""
from __future__ import annotations

import re

import pytest

from src.kernel.session_manager import db, db_lock

_PREFIX = "enc5374"
_ENVELOPE_RE = re.compile(r"^[A-Za-z0-9_-]+:[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$")


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE ?", (f"%{_PREFIX}%",))
        try:
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE ?",
                      (f"%{_PREFIX}%",))
        except Exception:
            pass
        _mg_db.commit()


def _rk(tag: str, provider: str = "github") -> str:
    return f"{provider}:o/{_PREFIX}-{tag}"


def _raw(repo_key: str) -> str:
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    return (row[0] if row else "") or ""


def _insert_plaintext(repo_key: str, secret: str):
    """模拟升级前写入的存量明文行。"""
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, webhook_secret) VALUES (?,?,?,?,?,?)",
            (repo_key, "o", _PREFIX, f"o/{_PREFIX}", 0, secret))
        _mg_db.commit()


# ===========================================================================
# A. 写点
# ===========================================================================

def test_add_managed_repo_writes_envelope_and_reads_plaintext():
    from src.domains.mgmt.user.db import add_managed_repo, get_webhook_secret

    rk = _rk("write")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1, webhook_secret="S-plain-in")

    raw = _raw(rk)
    assert _ENVELOPE_RE.match(raw), f"库里必须是 kid:nonce:ct 信封：{raw!r}"
    assert get_webhook_secret(rk) == "S-plain-in"


def test_add_managed_repo_does_not_double_encrypt_existing():
    from src.domains.mgmt.user.db import add_managed_repo

    rk = _rk("no-double")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1, webhook_secret="S-old")
    first = _raw(rk)
    add_managed_repo(rk, "o", _PREFIX, webhook_id=2)   # 不传 secret → 保留分支
    assert _raw(rk) == first, "保留分支改写了已存密文（二次加密）"


def test_set_managed_repo_webhook_secret_readback_compares_plaintext():
    from src.domains.mgmt.user.db import (add_managed_repo, get_webhook_secret,
                                          set_managed_repo_webhook_secret)

    rk = _rk("set")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1)   # 先建行（set 只做 UPDATE）
    assert set_managed_repo_webhook_secret(rk, "S-set", actor_user_id="u-1") is True
    assert _ENVELOPE_RE.match(_raw(rk)), "set 也必须落密文"
    assert get_webhook_secret(rk) == "S-set", "回读比对须解密后再比，否则永远不一致"


# ===========================================================================
# B/C. 兼容与失败方向
# ===========================================================================

def test_legacy_plaintext_row_still_readable():
    from src.domains.mgmt.user.db import get_webhook_secret, get_webhook_token_by_repo

    rk = _rk("legacy")
    _insert_plaintext(rk, "S-legacy-plain")
    assert get_webhook_secret(rk) == "S-legacy-plain"
    assert get_webhook_token_by_repo(f"o/{_PREFIX}-legacy", provider="github") == "S-legacy-plain"


def test_missing_kid_fails_closed_without_leaking_value(caplog):
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.mgmt.user.db import (get_webhook_secret,
                                          get_webhook_secret_by_repo_key_any,
                                          get_webhook_verify_token)

    rk = _rk("nokid")
    bad = "deadkid:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAA"
    _insert_plaintext(rk, bad)

    with caplog.at_level("WARNING"):
        assert get_webhook_secret(rk) == ""
        assert get_webhook_verify_token(rk) == ""
        assert get_webhook_secret_by_repo_key_any(f"o/{_PREFIX}-nokid", provider="github") == ""
        assert MgmtServiceLocal().get_repo_webhook_config(rk)["webhook_token"] == ""

    assert bad not in caplog.text and "deadkid" not in caplog.text


# ===========================================================================
# D. 读点一致性
# ===========================================================================

def test_all_read_paths_agree_on_plaintext():
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.mgmt.user.db import (add_managed_repo, get_webhook_secret,
                                          get_webhook_secret_by_repo_key_any,
                                          get_webhook_token_by_repo,
                                          get_webhook_verify_token)

    rk = _rk("all", provider="gitcode")
    full = f"o/{_PREFIX}-all"
    add_managed_repo(rk, "o", _PREFIX, webhook_id=7, webhook_secret="S-contract")

    assert get_webhook_secret(rk) == "S-contract"
    assert get_webhook_verify_token(rk) == "S-contract"
    assert get_webhook_token_by_repo(full, provider="gitcode") == "S-contract"
    assert get_webhook_token_by_repo(full) == "S-contract"          # 无 provider 分支
    assert get_webhook_secret_by_repo_key_any(full, provider="gitcode") == "S-contract"

    cfg = MgmtServiceLocal().get_repo_webhook_config(rk)
    assert cfg["webhook_token"] == "S-contract", f"runtime 验签契约必须回明文：{cfg}"
    assert cfg["webhook_secret_source"] == "webhook_secret"


def test_global_swap_encodes_before_db_write():
    """全局换发：写上游 hook 用明文，写库必须过 `_encode_webhook_secret`。"""
    import inspect

    from src.domains.mgmt.admin import config_store

    src_text = inspect.getsource(config_store.global_bot_token_swap)
    assert "_encode_webhook_secret as _enc_ws" in src_text, "换发路径必须加密后才落库"
    assert "_wh_secret_db" in src_text, "落库参数与写 hook 的明文密文必须分开"