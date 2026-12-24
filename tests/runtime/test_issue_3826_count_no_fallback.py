import inspect
import os
import re
import socket
from pathlib import Path

import pytest

from src.domains.runtime.routes import issues as rt
from src.kernel import db_registry

_RUNTIME_DSN = "mysql://user:<password>@127.0.0.1:3306/test_runtime?charset=utf8mb4"
_PROCESS_DB = "test_mgmt"


class _FallbackBomb:

    def cursor(self, *a, **kw):
        raise AssertionError("COUNT/游标回落到了进程主库（Issue #3826 回归）")

    def commit(self, *a, **kw):
        raise AssertionError("commit 回落到了进程主库（Issue #3826 回归）")

    def rollback(self, *a, **kw):
        raise AssertionError("rollback 回落到了进程主库（Issue #3826 回归）")


class _FailingMain:

    def __init__(self, error):
        self.error = error

    def cursor(self, *a, **kw):
        err = self.error

        class _Cur:
            def execute(self, *a, **kw):
                raise err

            def fetchone(self):
                return (0,)

            def close(self):
                pass

        return _Cur()

    def commit(self):
        pass

    def rollback(self):
        pass


def _three_db_topology(monkeypatch, runtime_dsn: "str | None" = _RUNTIME_DSN):
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("DEVOPS_DB_NAME", _PROCESS_DB)
    if runtime_dsn:
        monkeypatch.setenv("GRAPE_DSN_RUNTIME", runtime_dsn)
    else:
        monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)
    monkeypatch.delenv("GRAPE_DSN_MGMT", raising=False)
    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)


_MINE_DEFAULTS = dict(status="", repo_key="", sort_order="desc", mode="default",
                      created_by_me="", assignees="", creators="", statuses="",
                      scene_id="", q="")


def _stub_queries(monkeypatch, items):
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: [dict(it) for it in items])
    monkeypatch.setattr(ic, "_get_gitcode_user_by_user_id", lambda *a, **k: "alice")


def _call_mine(**overrides):
    kwargs = dict(_MINE_DEFAULTS)
    kwargs.update(overrides)
    return rt.my_issues(**kwargs)


def test_missing_runtime_dsn_cursor_raises_instead_of_falling_back(monkeypatch):
    _three_db_topology(monkeypatch, runtime_dsn=None)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FallbackBomb(), raising=False)

    with pytest.raises(db_registry.DomainUnavailable) as ei:
        rt._rt_db.cursor()

    assert ei.value.domain == "runtime"
    assert "GRAPE_DSN_RUNTIME" in str(ei.value), (
        "异常必须点名缺失的变量，否则线上仍无法与「旧进程」区分")


def test_missing_runtime_dsn_commit_rollback_do_not_touch_process_db(monkeypatch):
    _three_db_topology(monkeypatch, runtime_dsn=None)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FallbackBomb(), raising=False)

    rt._rt_db.commit()
    rt._rt_db.rollback()


def test_count_issues_degrades_to_none_without_fallback(monkeypatch, caplog):
    _three_db_topology(monkeypatch, runtime_dsn=None)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FallbackBomb(), raising=False)

    with caplog.at_level("WARNING"):
        assert rt._count_issues("1=1", [], label="issues mine") is None

    assert "issues mine: count failed" in caplog.text
    assert "route=unavailable" in caplog.text


def test_mine_paged_count_unavailable_returns_null_total_and_page_inferred_has_more(monkeypatch):
    _three_db_topology(monkeypatch, runtime_dsn=None)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FallbackBomb(), raising=False)
    _stub_queries(monkeypatch, [{"id": i, "title": f"issue-{i}"} for i in range(20)])

    out = _call_mine(per_page=20, page=1, user={"id": "u3826"})

    assert out["total"] is None
    assert out["has_more"] is True, "满页应推断还有下一页"
    assert len(out["issues"]) == 20


def test_mine_paged_count_unavailable_partial_page_has_more_false(monkeypatch):
    _three_db_topology(monkeypatch, runtime_dsn=None)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FallbackBomb(), raising=False)
    _stub_queries(monkeypatch, [{"id": i, "title": f"issue-{i}"} for i in range(4)])

    out = _call_mine(per_page=20, page=3, user={"id": "u3826"})

    assert out["total"] is None
    assert out["has_more"] is False, "未满页应推断已到末页"


def test_count_failure_log_carries_route_target_pid_host(monkeypatch, caplog):
    _three_db_topology(monkeypatch)

    class _BoomConn:
        def cursor(self, *a, **kw):
            raise RuntimeError("runtime db down")

        def close(self):
            pass

    monkeypatch.setattr(db_registry, "new_connection",
                        lambda d, autocommit=True: _BoomConn())

    with caplog.at_level("WARNING"):
        assert rt._count_issues("1=1", [], label="issues mine") is None

    text = caplog.text
    assert "issues mine: count failed" in text
    assert "route=domain" in text, f"域路由未标注: {text}"
    _expect_db = db_registry.database_of("runtime") or "-"
    assert f"target_db={_expect_db}" in text, f"目标库名缺失: {text}"
    assert f"pid={os.getpid()}" in text, f"pid 缺失: {text}"
    assert f"host={socket.gethostname()}" in text, f"host 缺失: {text}"
    assert "dummyDsnPass" not in text, "口令泄漏进日志"
    assert "rt_user" not in text, "账号泄漏进日志"
    assert "mysql://" not in text, "完整 DSN 泄漏进日志"


def test_count_failure_log_reports_local_route(monkeypatch, caplog):
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    for d in ("MGMT", "RUNTIME", "INSIGHT"):
        monkeypatch.delenv(f"GRAPE_DSN_{d}", raising=False)
    monkeypatch.setenv("DEVOPS_DB_NAME", _PROCESS_DB)
    import src.domains.runtime.db_read as db_read
    monkeypatch.setattr(db_read, "_thread_reader_conn",
                        lambda: _FailingMain(RuntimeError("process db down")))

    with caplog.at_level("WARNING"):
        assert rt._count_issues("1=1", [], label="issues") is None

    text = caplog.text
    assert "issues: count failed" in text
    assert "route=local" in text, f"local 路由未标注: {text}"
    assert f"target_db={_PROCESS_DB}" in text, f"进程库名缺失: {text}"
    assert f"pid={os.getpid()}" in text


def test_domain_proxy_uses_kernel_route_of_only():
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(rt._DomainDbProxy)))
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}

    assert "route_of" in attrs, "代理未走内核唯一路由判定 db_registry.route_of"
    assert "uses_own_dsn" not in attrs, (
        "_DomainDbProxy 仍有自己的回落判定（uses_own_dsn ? DSN : 主库），"
        "与 db_registry.route_of 契约并存 → Issue #3826 根因")
    assert "current_domain" not in attrs, (
        "代理仍在用 current_domain 自行分支——路由判定应收敛到 route_of")


_SRC = Path(rt.__file__).resolve().parents[3]
_COUNT_RE = re.compile(r"COUNT\(\*\)\s+FROM\s+issue\b", re.IGNORECASE)
_ALLOWED_COUNT_SITES = {
    "domains/runtime/routes/issues.py": 1,
    "domains/runtime/migrations_ddl.py": 1,
    "domains/runtime/public/__init__.py": 1,
}


def test_no_third_bare_issue_count_in_src():
    found = {}
    for path in _SRC.rglob("*.py"):
        rel = str(path.relative_to(_SRC))
        n = len(_COUNT_RE.findall(path.read_text(encoding="utf-8")))
        if n:
            found[rel] = n

    assert found == _ALLOWED_COUNT_SITES, (
        "issue 表 COUNT 站点发生漂移：路由层必须收口到 _count_issues（走 _rt_db/runtime 域），"
        f"实际={found}，允许={_ALLOWED_COUNT_SITES}")


def test_route_level_issue_count_lives_in_single_helper():
    helper = inspect.getsource(rt._count_issues)
    assert "SELECT COUNT(*) FROM issue WHERE {where}" in helper
    assert "runtime_read(_rt_db)" in helper, "COUNT 收口必须走 runtime_read(_rt_db) 单一读通道"
    assert "_rt_db.cursor()" not in helper, "COUNT 不得另起库分支/裸游标（与 runtime_read 重复）"
