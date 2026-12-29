"""Unit tests for shared inter-round QA PR delta limits."""
import pytest

from src.kernel import qa_delta_limits as limits


def _clear_env(monkeypatch):
    for name in (
        limits.GRAPE_QA_DELTA_GIT_TIMEOUT_ENV,
        "GRAPE_QA_DELTA_LIST_MAX_ITEMS",
        "GRAPE_QA_DELTA_PATH_MAX_CHARS",
        "GRAPE_QA_DELTA_INT_MAX",
    ):
        monkeypatch.delenv(name, raising=False)


def test_defaults(monkeypatch):
    _clear_env(monkeypatch)
    assert limits.qa_delta_git_timeout_s() == 3.0
    assert limits.qa_delta_int_limit("list_max_items") == 20
    assert limits.qa_delta_int_limit("path_max_chars") == 256
    assert limits.qa_delta_int_limit("int_max") == 2_147_483_647


def test_env_overrides_and_invalid_fallbacks(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv(limits.GRAPE_QA_DELTA_GIT_TIMEOUT_ENV, "1.25")
    assert limits.qa_delta_git_timeout_s() == 1.25
    for bad in ("0", "-1", "bad", "inf", "-inf", "nan"):
        monkeypatch.setenv(limits.GRAPE_QA_DELTA_GIT_TIMEOUT_ENV, bad)
        assert limits.qa_delta_git_timeout_s() == 3.0

    monkeypatch.setenv("GRAPE_QA_DELTA_LIST_MAX_ITEMS", "7")
    assert limits.qa_delta_int_limit("list_max_items") == 7
    monkeypatch.setenv("GRAPE_QA_DELTA_PATH_MAX_CHARS", "64")
    assert limits.qa_delta_int_limit("path_max_chars") == 64
    monkeypatch.setenv("GRAPE_QA_DELTA_INT_MAX", "100")
    assert limits.qa_delta_int_limit("int_max") == 100

    for env_name, key, default in (
        ("GRAPE_QA_DELTA_LIST_MAX_ITEMS", "list_max_items", 20),
        ("GRAPE_QA_DELTA_PATH_MAX_CHARS", "path_max_chars", 256),
        ("GRAPE_QA_DELTA_INT_MAX", "int_max", 2_147_483_647),
    ):
        for bad in ("0", "-5", "oops"):
            monkeypatch.setenv(env_name, bad)
            assert limits.qa_delta_int_limit(key) == default


def test_unknown_limit_key_raises():
    with pytest.raises(KeyError):
        limits.qa_delta_int_limit("missing_key")
