"""Issue #6605 — mgmt public：managed_repos legacy bot 列的物理存在性守卫。

生产现象：``historical column fallback hit (rc miss) field=bot_gitcode_token``——
rc miss 后 legacy 列读取是唯一兜底；但漂移库上该列可能不存在（视图快照过期
或新装库无列），此时发出的 SQL 是必然报错/必然空的噪声。

契约（对应 docs/issue-6605/plan.md S2）：
  1. 物理列不存在 → 不发 SQL、返回空串、每进程每列一条 WARNING（含修复指引）；
  2. 物理列存在 → 行为零变化（照常具名查询）；
  3. 探列自身失败 → fail-open（不拦截，保持既有行为）。

seam：mgmt public 的 ``_any_cursor``（与 legacy 读同一路由）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import logging  # noqa: E402

import pytest  # noqa: E402

import src.domains.mgmt.public as mp  # noqa: E402

_COLUMNS = ("repo_key", "bot_gitcode_token", "bot_username")


def _cursor(columns, error=None):
    class _Cur:
        def execute(self, sql, params=()):
            if error is not None:
                raise error
            self._rows = [(i, c, "text", 0, "", 0) for i, c in enumerate(columns)]
            return self

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return None

    class _Ctx:
        def __enter__(self):
            return _Cur()

        def __exit__(self, *a):
            return False

    return _Ctx()


def _seq_ctx(*ctxs):
    """按序取出的上下文序列：第一次探列、后续读 SQL。"""
    calls = {"n": 0}

    class _Seq:
        def __enter__(self):
            ctx = ctxs[min(calls["n"], len(ctxs) - 1)]
            calls["n"] += 1
            return ctx.__enter__()

        def __exit__(self, *a):
            return False

    return _Seq(), calls


@pytest.fixture(autouse=True)
def _reset():
    mp.reset_legacy_column_probe()
    yield
    mp.reset_legacy_column_probe()


def test_column_present_reads_normally(monkeypatch):
    monkeypatch.setattr(mp, "_any_cursor", lambda: _cursor(_COLUMNS))
    assert mp.repo_bot_token_from_legacy_column_any("gitcode:o/r", "bot_gitcode_token") == ""


def test_column_missing_returns_empty_without_sql(monkeypatch, caplog):
    """缺列 → 不发 legacy SQL（第二个上下文进不去）、返回空、一条 WARNING。"""
    caplog.set_level(logging.WARNING, logger="devops-bot")
    no_col = _cursor(_COLUMNS[:1] + _COLUMNS[2:])   # 无 bot_gitcode_token
    boom_calls = {"n": 0}

    class _Boom:
        def __enter__(self):
            raise AssertionError("legacy SQL must not be issued when column missing")

        def __exit__(self, *a):
            return False

    seq = [no_col, _Boom()]

    class _Seq:
        def __enter__(self):
            ctx = seq[boom_calls["n"]]
            boom_calls["n"] += 1
            return ctx.__enter__()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mp, "_any_cursor", lambda: _Seq())
    assert mp.repo_bot_token_from_legacy_column_any("gitcode:o/r", "bot_gitcode_token") == ""
    warns = [r for r in caplog.records if r.levelname == "WARNING"
             and "bot_gitcode_token" in r.getMessage()]
    assert warns, "缺列必须打一条 WARNING"
    assert "managed_repos" in warns[0].getMessage()


def test_probe_failure_fails_open(monkeypatch):
    """探列失败 → fail-open：照常发具名查询（保持既有行为）。"""
    calls = {"n": 0}

    class _Seq:
        def __enter__(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("probe db down")
            return _cursor(_COLUMNS).__enter__()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mp, "_any_cursor", lambda: _Seq())
    assert mp.repo_bot_token_from_legacy_column_any("gitcode:o/r", "bot_gitcode_token") == ""
    assert calls["n"] == 2
