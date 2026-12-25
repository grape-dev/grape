import pytest

from src.kernel import git_limits


@pytest.mark.parametrize("raw,expected", [
    ("240", 240),
    ("600.5", 600),
    ("inf", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),
    ("1e400", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),
    ("0.5", 1),
    ("", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),
    ("abc", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),
    ("-5", int(git_limits.DEFAULT_GIT_CLONE_TIMEOUT)),
])
def test_resolve_clone_timeout_env_and_dirty_values(monkeypatch, raw, expected):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, raw)
    assert git_limits.resolve_clone_timeout() == expected


def test_resolve_accepts_caller_default(monkeypatch):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "bad")
    assert git_limits.resolve_clone_timeout(default=120.0) == 120


def test_resolve_watchdog_margin_is_read_per_call(monkeypatch):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV, "15")
    first = git_limits.resolve_watchdog_margin()
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_WATCHDOG_MARGIN_ENV, "45")
    second = git_limits.resolve_watchdog_margin()
    assert (first, second) == (15.0, 45.0)


def test_resolve_is_read_per_call(monkeypatch):
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "300")
    first = git_limits.resolve_clone_timeout()
    monkeypatch.setenv(git_limits.GRAPE_GIT_CLONE_TIMEOUT_ENV, "450")
    second = git_limits.resolve_clone_timeout()
    assert (first, second) == (300, 450)
