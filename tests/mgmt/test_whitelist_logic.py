import pytest
from unittest.mock import MagicMock, patch


def _reset_whitelist_cache():
    import src.kernel.config as cfg
    cfg._WL_ENABLED_CACHE = None
    cfg._WL_CACHE_TS = 0.0


def _make_mock_db(table_count=0, whitelist_rows=None):
    mock_cursor = MagicMock()

    def _execute(sql, params=()):
        sql_upper = sql.upper().strip()
        if "COUNT(*)" in sql_upper:
            mock_cursor.fetchone.return_value = (table_count,)
            return mock_cursor
        elif "FROM LOGIN_WHITELIST WHERE PROVIDER=?" in sql_upper:
            mock_cursor.fetchone.return_value = whitelist_rows
            return mock_cursor
        mock_cursor.fetchone.return_value = None
        return mock_cursor

    mock_cursor.execute = MagicMock(side_effect=_execute)
    mock_db = MagicMock()
    mock_db.cursor.return_value = mock_cursor

    mock_lock = MagicMock()
    mock_lock.__enter__ = MagicMock(return_value=None)
    mock_lock.__exit__ = MagicMock(return_value=False)

    return mock_db, mock_lock


def _run_is_user_allowed(meta_value, table_count, whitelist_rows, provider, login):
    _reset_whitelist_cache()
    mock_db, mock_lock = _make_mock_db(table_count, whitelist_rows)

    with patch('src.kernel.session_manager.db', mock_db), \
         patch('src.kernel.session_manager.db_lock', mock_lock), \
         patch('src.domains.mgmt.user.db.get_meta_value', return_value=meta_value):
        _reset_whitelist_cache()
        from src.kernel.config import is_user_allowed
        return is_user_allowed(provider, login)


def test_whitelist_disabled_allows_all():
    result = _run_is_user_allowed("", 0, None, "gitcode", "anyuser")
    assert result is True


def test_whitelist_enabled_blocks_non_whitelisted():
    result = _run_is_user_allowed("true", 1, None, "gitcode", "bob")
    assert result is False


def test_whitelist_enabled_allows_whitelisted():
    result = _run_is_user_allowed("true", 1, (1,), "gitcode", "alice")
    assert result is True


def test_whitelist_cross_platform_isolation():
    result1 = _run_is_user_allowed("true", 1, (1,), "gitcode", "alice")
    assert result1 is True
    result2 = _run_is_user_allowed("true", 1, None, "github_username", "bob")
    assert result2 is False


def test_whitelist_empty_table_enabled_denies_all():
    result = _run_is_user_allowed("true", 0, None, "gitcode", "anyuser")
    assert result is False


def test_whitelist_invalid_column():
    result = _run_is_user_allowed("true", 1, (1,), "gitcode; DROP TABLE--", "alice")
    assert result is False


def test_whitelist_explicit_disabled_allows_all():
    result = _run_is_user_allowed("false", 1, (1,), "gitcode", "bob")
    assert result is True
