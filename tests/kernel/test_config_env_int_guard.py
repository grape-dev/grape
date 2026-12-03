"""CS3-08 回归：整型 env 的受控解析（PR #2871）。

背景：`int(os.environ.get("SKILL_MAX_EXTRACT_BYTES", ...))` 直接写在模块顶层时，
运维把 env 填成 `100MB` / 空串 / 负数会让 import 抛 ValueError，连带导入该模块的
路由整体启动失败（上传侧 skills.py 与接管侧 takeover.py 共用同一枚 env）。
`src.kernel.config.env_int` 是唯一出口：非法值只告警并回退默认，不在导入期抛错。
"""

from src.kernel import config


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


def test_skill_limits_share_one_parser():
    """上传侧与接管侧必须同源解析同一枚 env（CS1-14/CS3-08 的耦合点）。"""
    from src.domains.mgmt.routes import skills as skills_route
    from src.domains.runtime.engine import takeover as takeover_engine

    assert skills_route.MAX_EXTRACT_BYTES == takeover_engine.SKILL_ZIP_MAX_BYTES
    assert skills_route.MAX_EXTRACT_BYTES == config.env_int(
        "SKILL_MAX_EXTRACT_BYTES", 100 * 1024 * 1024)