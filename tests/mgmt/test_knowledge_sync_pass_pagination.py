"""知识同步分页必须逐行推进游标。

`_knowledge_sync_pass` 用 `id > cursor` 翻页，游标只在一行真正处理完成后才推进。
文件不存在的行、已记入跳过集的行都会 `continue`：这条路径一旦绕过游标赋值，下一轮
会取回同一批 500 行，页长恒等于上限、`if len(rows) < 500` 永不成立，于是单轮变成
无限循环，每行每轮各进一次进程全局 db_lock（生产实测把 mgmt 锁占用推到 100%）。

本用例把「整批文件都不可达」这一输入喂进去，断言分页查询次数有界：游标不推进时
同一批行会被反复取回，查询次数越过分页次数上限。
"""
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
    # 基线补扫必须收到与本轮同一个截止时刻：它逐 repo 写 OBS，一旦跑在预算外，
    # 一轮仍可能越过同步租期被另一实例判死抢跑。
    assert len(baseline_deadlines) == 1, "基线补扫应被调用一次: %r" % (baseline_deadlines,)
    _d = baseline_deadlines[0]
    assert isinstance(_d, float), "基线补扫必须收到截止时刻，不能走默认 None: %r" % (_d,)
    _t = time.time()
    assert _d >= _t - 5, "截止时刻不应早于当前: %r" % (_d,)
    assert _d <= _t + knowledge._SYNC_MAX_SECONDS + 5, "截止时刻应在预算内: %r" % (_d,)
