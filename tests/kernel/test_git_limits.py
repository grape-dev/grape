"""git 超时上限的共享解析（引擎建树与建箱共用同一取值与取整）。"""
import pytest

from src.kernel import git_limits


@pytest.mark.parametrize("raw,expected", [
    ("240", 240),
    ("600.5", 600),                                   # 整秒：取整只在 resolver 里做一次
    ("inf", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),    # 非有限值不得 int() 溢出
    ("1e400", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),  # 同上（float 溢出为 inf）
    ("0.5", 1),                                            # 正小数取整不得落到 0（会立刻超时）
    ("", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),       # 空串按脏值处理
    ("abc", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),    # 非数字
    ("-5", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),     # 非正
])
def test_resolve_clone_timeout_env_and_dirty_values(monkeypatch, raw, expected):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, raw)
    assert git_limits.resolve_clone_timeout() == expected


def test_resolve_accepts_caller_default(monkeypatch):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "bad")
    assert git_limits.resolve_clone_timeout(default=120.0) == 120


def test_resolve_watchdog_margin_is_read_per_call(monkeypatch):
    """余量同样按调用读取，不在模块导入时定格（与 clone 窗口同一语义）。"""
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV, "15")
    first = git_limits.resolve_watchdog_margin()
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV, "45")
    second = git_limits.resolve_watchdog_margin()
    assert (first, second) == (15.0, 45.0)


def test_resolve_is_read_per_call(monkeypatch):
    """调用时解析：进程导入后再改 env 也要生效——建箱与建树共用这一处解析。"""
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "300")
    first = git_limits.resolve_clone_timeout()
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "450")
    second = git_limits.resolve_clone_timeout()
    assert (first, second) == (300, 450)
