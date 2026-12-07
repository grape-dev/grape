"""CS3-08 回归：整型 env 的受控解析（PR #2871）。

背景：`int(os.environ.get("SKILL_MAX_EXTRACT_BYTES", ...))` 直接写在模块顶层时，
运维把 env 填成 `100MB` / 空串 / 负数会让 import 抛 ValueError，连带导入该模块的
路由整体启动失败（上传侧 skills.py 与接管侧 takeover.py 共用同一枚 env）。
`src.kernel.config.env_int` 是唯一出口：非法值只告警并回退默认，不在导入期抛错。
"""

from src.kernel import config
from src.kernel.config import env_int


def test_env_int_uses_default_when_unset(monkeypatch):
    monkeypatch.delenv("GRAPE_TEST_ENV_INT", raising=False)
    assert config.env_int("GRAPE_TEST_ENV_INT", 4242) == 4242


def test_env_int_parses_valid_number(monkeypatch):
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", " 1024 ")
    assert config.env_int("GRAPE_TEST_ENV_INT", 0) == 1024


def test_env_int_falls_back_on_garbage(monkeypatch):
    """非整数（100MB / 空串）回退默认值，绝不抛 ValueError。"""
    for bad in ("100MB", "", "  ", "10.5", "1e6"):
        monkeypatch.setenv("GRAPE_TEST_ENV_INT", bad)
        assert config.env_int("GRAPE_TEST_ENV_INT", 77) == 77


def test_env_int_clamps_below_minimum(monkeypatch):
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", "0")
    assert config.env_int("GRAPE_TEST_ENV_INT", 99, minimum=1) == 1
    monkeypatch.setenv("GRAPE_TEST_ENV_INT", "-5")
    assert config.env_int("GRAPE_TEST_ENV_INT", 99, minimum=1) == 1


def test_skill_limits_default_to_the_upload_cap(monkeypatch):
    """未单独配置接管侧 env 时，沿用上传侧 SKILL_MAX_EXTRACT_BYTES（不产生静默漂移）。"""
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.delenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", raising=False)
    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "1234")
    assert takeover_engine._skill_zip_max_bytes() == 1234


def test_takeover_zip_cap_can_be_decoupled(monkeypatch):
    """接管侧「原始包体积」可独立于上传侧「解压后总量」配置（第 6 轮整改）。"""
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "1000000")
    monkeypatch.setenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", "4096")
    assert takeover_engine._skill_zip_max_bytes() == 4096


def test_takeover_zip_cap_falls_back_when_dirty(monkeypatch):
    """接管侧 env 填脏值 → 回落到上传侧上限，不抛错。"""
    from src.domains.runtime.engine import takeover as takeover_engine

    monkeypatch.setenv("SKILL_MAX_EXTRACT_BYTES", "2048")
    monkeypatch.setenv("SKILL_TAKEOVER_ZIP_MAX_BYTES", "4MB")
    assert takeover_engine._skill_zip_max_bytes() == 2048

def test_env_int_clamps_above_maximum(monkeypatch):
    """B2 上界防护（PR #3058）：越上界钳制到上界值（显式调大的最近合法值），不回退默认。"""
    monkeypatch.setenv("T3_TEST_ENV_INT", "5000")
    assert env_int("T3_TEST_ENV_INT", 20, maximum=200) == 200


def test_env_int_maximum_none_keeps_value(monkeypatch):
    """无上界声明（default None）时行为不变：不钳制。"""
    monkeypatch.setenv("T3_TEST_ENV_INT", "5000")
    assert env_int("T3_TEST_ENV_INT", 20) == 5000


def test_env_int_maximum_within_bound(monkeypatch):
    """界内值原样通过。"""
    monkeypatch.setenv("T3_TEST_ENV_INT", "150")
    assert env_int("T3_TEST_ENV_INT", 20, maximum=200) == 150
