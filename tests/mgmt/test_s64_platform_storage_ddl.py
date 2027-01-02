"""managed_repos 存量凭据列（legacy column）的建列 / 写库契约。

历史背景（为什么改样例平台）
---------------------------
本文件原先拿 gitee 当「有物理列」的样例平台。gitee / gitlab 已在 F4/D106
终态化：``configs/platforms/gitee.json`` **显式声明**

    "token_storage_field": "",   "webhook_token_field": ""

（显式空串 ≠ 键缺席 —— 键缺席才会回落到派生列名 ``bot_<provider>_token``），
仓库凭据唯一落点 = ``grape_t_repo_credentials`` 单表，运行侧读取口径见
``repo_has_bot_credential`` 的「空卡列平台不在读序内」。

于是「gitee 卡注册后必须长出 bot_gitee_token 列」这句话本身变成了对已退役行为
的断言：三条用例长期红着，而红噪音恰好把真回归埋掉。

现在的口径
----------
1. 存量列机制仍在服务 gitcode / github（卡未声明 → 回落派生列名），用它验证
   建列、幂等、每次启动补列；
2. 终态平台（gitee）另立用例，钉住「传列名键也不会重新长出物理列」。
"""
import uuid

import pytest

from src.kernel.session_manager import db, db_lock

# 未声明 token_storage_field / webhook_token_field → 回落派生列名，
# 即 managed_repos 上真实存在 bot_gitcode_token / gitcode_webhook_token。
LEGACY_LEGACY_COLS = ("bot_gitcode_token", "gitcode_webhook_token")
# 终态平台：无物理列，凭据只落 grape_t_repo_credentials。
TERMINAL_PROVIDER = "gitee"
TERMINAL_COLS = ("bot_gitee_token", "gitee_webhook_token")


def _cols(table="managed_repos"):
    with db_lock:
        cols = [r[1] for r in db.cursor().execute(f"PRAGMA table_info({table})").fetchall()]
        db.commit()
    return set(cols)


def _drop_col(col):
    with db_lock:
        try:
            db.cursor().execute(f"ALTER TABLE managed_repos DROP COLUMN {col}")
        except Exception:
            pass
        db.commit()


def _row(repo_key):
    with db_lock:
        r = db.cursor().execute("SELECT * FROM managed_repos WHERE repo_key=?", (repo_key,)).fetchone()
        cols = [c[1] for c in db.cursor().execute("PRAGMA table_info(managed_repos)").fetchall()]
        db.commit()
        return dict(zip(cols, r)) if r else None


def test_platform_cards_declare_expected_storage_shape():
    """卡声明与用例前提必须一致：gitcode 走派生列，gitee 是终态空串。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card

    gitcode = get_platform_card("gitcode")
    assert gitcode is not None
    assert gitcode.token_storage_field == "bot_gitcode_token"
    assert gitcode.webhook_token_field == "gitcode_webhook_token"

    gitee = get_platform_card(TERMINAL_PROVIDER)
    assert gitee is not None
    assert gitee.token_storage_field == "", "gitee 已是终态：不得声明物理列"
    assert gitee.webhook_token_field == "", "gitee 已是终态：不得声明物理列"


def test_ensure_columns_restores_derived_columns():
    from src.api.db_setup import _ensure_platform_storage_columns

    for col in LEGACY_LEGACY_COLS:
        _drop_col(col)
    cols = _cols()
    assert not any(c in cols for c in LEGACY_LEGACY_COLS)

    _ensure_platform_storage_columns()
    cols = _cols()
    for col in LEGACY_LEGACY_COLS:
        assert col in cols, f"{col} 未被 _ensure_platform_storage_columns 补回"

    # 幂等：再跑一次不得报错、不得重复加列
    _ensure_platform_storage_columns()
    cols = _cols()
    for col in LEGACY_LEGACY_COLS:
        assert col in cols


def test_ensure_columns_does_not_resurrect_terminal_provider_columns():
    """终态平台（gitee）不该因为跑一遍补列就长出物理列。"""
    from src.api.db_setup import _ensure_platform_storage_columns

    _ensure_platform_storage_columns()
    cols = _cols()
    resurrected = [c for c in TERMINAL_COLS if c in cols]
    assert not resurrected, (
        f"终态平台被重新长出物理列 {resurrected}："
        f"card.token_storage_field 应为空串（凭据只落 grape_t_repo_credentials）"
    )


def test_add_managed_repo_routes_credential_keys_to_single_table():
    """传列名键也只落 grape_t_repo_credentials，managed_repos 存量列保持空。"""
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.user.db import get_repo_credential_value
    from src.api.db_setup import _ensure_platform_storage_columns

    _ensure_platform_storage_columns()
    rk = "gitcode:acme/s64web%s" % uuid.uuid4().hex[:4]
    try:
        ok = udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                 **{"bot_gitcode_token": "bt", "gitcode_webhook_token": "wt"})
        assert ok is True
        row = _row(rk)
        assert row["bot_gitcode_token"] == "", "S82 后凭据列冻结：不再双写 managed_repos"
        assert row["gitcode_webhook_token"] == ""
        assert get_repo_credential_value(rk, "bot") == "bt"
        assert get_repo_credential_value(rk, "webhook") == "wt"
        # 二次写入只改 bot，webhook 必须保留（保留语义不能被 upsert 打掉）
        ok = udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                 **{"bot_gitcode_token": "bt2"})
        assert ok is True
        assert get_repo_credential_value(rk, "bot") == "bt2"
        assert get_repo_credential_value(rk, "webhook") == "wt"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()


def test_add_managed_repo_terminal_provider_creates_no_column():
    """终态平台传列名键：写进 rc 单表，且不因这次写入新建物理列。"""
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.user.db import get_repo_credential_value

    rk = "%s:acme/s64term%s" % (TERMINAL_PROVIDER, uuid.uuid4().hex[:4])
    try:
        assert udb.add_managed_repo(rk, "acme", rk.split("/")[-1],
                                   **{"bot_gitee_token": "bt", "gitee_webhook_token": "wt"}) is True
        assert get_repo_credential_value(rk, "bot") == "bt"
        assert get_repo_credential_value(rk, "webhook") == "wt"
        cols = _cols()
        for col in TERMINAL_COLS:
            assert col not in cols, f"终态平台写库不得新建物理列 {col}"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.commit()


def test_add_managed_repo_rejects_illegal_column():
    from src.domains.mgmt.user import db as udb
    rk = "gitcode:acme/bad%s" % uuid.uuid4().hex[:4]
    try:
        with pytest.raises(ValueError):
            udb.add_managed_repo(rk, "acme", "bad", **{"bot_gitcode_token; DROP TABLE x": "v"})
        assert _row(rk) is None
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.commit()


def test_columns_created_on_every_boot():
    """盖章库（迁移段已全部跳过）仍要在每次 init_database 补派生列。

    这是 ``_ensure_platform_storage_columns`` 存在的理由：它挂在
    ``init_database`` 里迁移段**之外**（src/api/db_setup.py），不靠迁移盖章，
    所以新接入平台的存量库升级后也能拿到列。
    """
    _drop_col("bot_gitcode_token")
    assert "bot_gitcode_token" not in _cols()
    from src.api.db_setup import init_database
    init_database()
    assert "bot_gitcode_token" in _cols(), (
        "init_database 启动未补派生列（补列段被挪进迁移盖章区？）")
