
from src.kernel import config
from src.kernel.config import env_int


def test_env_int_uses_default_when_unset(monkeypatch):
    monkeypatch.delenv("GRAPE_TEST_ENV_INT", raising=False)
    assert config.env_int("GRAPE_TEST_ENV_INT", 4242) == 4242


def test_env_int_parses_valid_number(monkeypatch):
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", " 1024 ")
    assert config.env_int("GRAPE_TEST_ENV_INT", 0) == 1024


def test_env_int_falls_back_on_garbage(monkeypatch):
    for bad in ("100MB", "", "  ", "10.5", "1e6"):
        monkeypatch.setenv("GRAPE_TEST_ENV_INT", bad)
        assert config.env_int("GRAPE_TEST_ENV_INT", 77) == 77


def test_env_int_clamps_below_minimum(monkeypatch):
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", "0")
    assert config.env_int("GRAPE_TEST_ENV_INT", 99, minimum=1) == 1
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", "-5")
    assert config.env_int("GRAPE_TEST_ENV_INT", 99, minimum=1) == 1


def test_skill_limits_default_to_the_upload_cap(monkeypatch):
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.delenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", raising=False)
    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "1234")
    assert takeover_engine._skill_zip_max_bytes() == 1234


def test_takeover_zip_cap_can_be_decoupled(monkeypatch):
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "1000000")
    monkeypatch.setenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", "4096")
    assert takeover_engine._skill_zip_max_bytes() == 4096


def test_takeover_zip_cap_falls_back_when_dirty(monkeypatch):
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "2048")
    monkeypatch.setenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", "4MB")
    assert takeover_engine._skill_zip_max_bytes() == 2048

def test_env_int_clamps_above_maximum(monkeypatch):
    monkeypatch.setenv("T3_TEST_ENV_INT", "5000")
    assert env_int("T3_TEST_ENV_INT", 20, maximum=200) == 200


def test_env_int_maximum_none_keeps_value(monkeypatch):
    monkeypatch.setenv("T3_TEST_ENV_INT", "5000")
    assert env_int("T3_TEST_ENV_INT", 20) == 5000


def test_env_int_maximum_within_bound(monkeypatch):
    monkeypatch.setenv("T3_TEST_ENV_INT", "150")
    assert env_int("T3_TEST_ENV_INT", 20, maximum=200) == 150
