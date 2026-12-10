"""Issue #6605 — plugin_state 的 scope/owner_id 契约列守卫。

生产根因：`grape_t_plugin_registry`（owner=mgmt）在非 owner 库只有跨域视图（列快照）
或没有视图；`visibility_sql` 引用 `scope`/`owner_id`（含 `r.scope` 别名）→ 缺列 1054
→ 读取恒失败 → registry-only 降级 + 逐请求 WARNING 刷屏。

本文件锁四条契约（对应 spec.md S1）：
  1. 缺列时 disabled/hidden 返回 None（fail-closed，不执行必然 1054 的 SQL）；
  2. 缺列时每进程只产出一条含表名/缺列/期望迁移版本/修复命令的 ERROR；
  3. registry-only 的 WARNING 每进程每原因一次，请求次数增加不新增告警；
  4. 列在位（探测通过）时读取行为零变化（正常返回集合）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.domains.runtime.engine import plugin_state as ps  # noqa: E402
from src.kernel import session_manager  # noqa: E402


class _ExplodingCursor:
    """任何 SQL 都直接断言失败——用于证明缺列守卫没有发 SQL。"""

    def execute(self, *a, **kw):  # pragma: no cover - 命中即失败
        raise AssertionError("SQL must not be issued when scope columns are missing")


class _ExplodingDB:
    def cursor(self):
        return _ExplodingCursor()


@pytest.fixture(autouse=True)
def _reset_probe():
    ps.reset_registry_scope_probe()
    ps._REGISTRY_ONLY_WARNED.clear()
    yield
    ps.reset_registry_scope_probe()
    ps._REGISTRY_ONLY_WARNED.clear()


def _force_missing(monkeypatch):
    monkeypatch.setattr(ps, "_registry_scope_columns_present", lambda: False)


def _no_sql(monkeypatch):
    monkeypatch.setattr(session_manager, "db", _ExplodingDB())


def test_missing_columns_disable_reads_without_sql(monkeypatch):
    """缺列 → disabled/hidden=None（fail-closed）、registry=[]，且全程零 SQL。"""
    _force_missing(monkeypatch)
    _no_sql(monkeypatch)
    assert ps._read_disabled_plugin_names("gitcode:o/r", "u1") is None
    assert ps._hidden_plugin_names("gitcode:o/r", "u1") is None
    assert ps._read_registry_plugins("gitcode:o/r", "u1") == []


def test_missing_columns_one_error_per_process(monkeypatch, caplog):
    """缺列告警每进程一条：含表名/缺列/期望迁移版本/修复命令，重复调用不刷。"""
    _force_missing(monkeypatch)
    _no_sql(monkeypatch)
    caplog.set_level("ERROR")
    for _ in range(5):
        ps._read_disabled_plugin_names("gitcode:o/r", "u1")
        ps._hidden_plugin_names("gitcode:o/r", "u1")
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errs) == 1
    msg = errs[0].getMessage()
    assert "grape_t_plugin_registry" in msg
    assert "scope" in msg and "owner_id" in msg
    assert "202612040006" in msg
    assert "domain_view_freshness" in msg


def test_registry_only_warning_deduped_per_process(monkeypatch, caplog):
    """registry-only WARNING 每进程每原因一次：请求次数增加不新增告警。"""
    _force_missing(monkeypatch)
    _no_sql(monkeypatch)
    caplog.set_level("WARNING")
    for _ in range(5):
        ps.get_installed_plugins("gitcode:o/r", user_id="u1")
    warns = [r for r in caplog.records
             if r.levelname == "WARNING" and "registry-only" in r.getMessage()]
    assert len(warns) == 1
    assert "visibility filters unavailable" in warns[0].getMessage()


def test_real_columns_present_reads_normal():
    """列在位（真实测试库已带 scope/owner_id）→ 读取行为零变化，返回集合。"""
    assert ps._registry_scope_columns_present() is True
    names = ps._read_disabled_plugin_names("gitcode:issue6605/none", "u-none")
    assert isinstance(names, set)
    hidden = ps._hidden_plugin_names("gitcode:issue6605/none", "u-none")
    assert isinstance(hidden, set)
