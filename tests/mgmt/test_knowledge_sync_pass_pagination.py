import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

PAGE = 500
MAX_PAGE_QUERIES = 8


class _Cursor:
    def __init__(self, all_rows, counter):
        self._all = all_rows
        self._rows = []
        self._counter = counter

    def execute(self, sql, args=None):
        if "COUNT(*)" in sql:
            self._rows = []
            return self
        if "FROM agent_shared_knowledge" in sql:
            start = args[0] if args else 0
            self._counter.append(start)
            if len(self._counter) > MAX_PAGE_QUERIES:
                raise AssertionError(
                    "分页游标没有推进: 同一批行被反复取回 (%d 次)" % len(self._counter))
            self._rows = [r for r in self._all if r[0] > start][:PAGE]
            return self
        self._rows = []
        return self

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return (0,)


class _DB:
    def __init__(self, rows, counter):
        self._rows = rows
        self._counter = counter

    def cursor(self):
        return _Cursor(self._rows, self._counter)

    def commit(self):
        pass


def test_sync_pass_pagination_is_bounded(monkeypatch):
    import time

    from src.domains.mgmt import knowledge

    rows = [(i, "member/a%04d.md" % i, "member", "gitcode:o/r", "", 0) for i in range(1, PAGE + 1)]
    counter = []
    monkeypatch.setattr("src.kernel.session_manager.db", _DB(rows, counter))
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    monkeypatch.setattr("src.kernel.repo_key.workspace_repo_dir", lambda repo_key: "/nonexistent-repo")
    baseline_deadlines = []
    monkeypatch.setattr(knowledge, "_sync_baseline_files",
                        lambda deadline=None: baseline_deadlines.append(deadline))
    monkeypatch.setattr(knowledge, "_sync_not_found", set())

    knowledge._knowledge_sync_pass(storage=object())

    assert len(counter) <= 3, "分页查询次数应为一页满 + 一页空: %r" % (counter,)
    assert counter == sorted(counter), "游标必须单调推进: %r" % (counter,)
    assert len(baseline_deadlines) == 1, "基线补扫应被调用一次: %r" % (baseline_deadlines,)
    _d = baseline_deadlines[0]
    assert isinstance(_d, float), "基线补扫必须收到截止时刻，不能走默认 None: %r" % (_d,)
    _t = time.time()
    assert _d >= _t - 5, "截止时刻不应早于当前: %r" % (_d,)
    assert _d <= _t + knowledge._SYNC_MAX_SECONDS + 5, "截止时刻应在预算内: %r" % (_d,)
