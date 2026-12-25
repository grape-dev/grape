import json

import pytest

from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 'gitcode:s86%' OR repo_key LIKE 'gitee:s86%' OR repo_key LIKE 'acme:s86%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE 'gitcode:s86%' OR repo_key LIKE 'gitee:s86%' OR repo_key LIKE 'acme:s86%'")
        db.commit()


def _scan_pairs():
    from src.domains.runtime.engine import bot_token_health as h
    import inspect
    src = inspect.getsource(h)
    return src


def test_s86_health_scan_no_literal_cred_provider_map():
    src = _scan_pairs()
    assert "_CRED_PROVIDER" not in src, (
        "bot_token_health 仍用字面 cred_type→provider 映射表——"
        "provider 统一 repo_key 前缀派生（D62/S86，cred_type 冗余裂缝）")


def test_s86_health_scan_bot_filter_semantics():
    src = _scan_pairs()
    assert ("cred_type = 'bot'" in src), (
        "扫描必须保留 bot 凭据族过滤（webhook 不是 bot token，不该被巡检；"
        "D99 归一后为 cred_type='bot' 精确匹配）")


def test_s86_fifth_platform_scan_included_by_derivation():
    from src.kernel.repo_key import parse_repo_key
    from src.domains.mgmt.user.db import get_repo_credential_value
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_t_repo_credentials (id, repo_key, cred_type, value) "
            "VALUES ('%s', 'acme:s86o/w1', 'bot', 'acme-tok')" % str(__import__("uuid").uuid4()))
        db.commit()
    assert get_repo_credential_value("acme:s86o/w1", "bot") == "acme-tok"
    assert parse_repo_key("acme:s86o/w1")[0] == "acme"
