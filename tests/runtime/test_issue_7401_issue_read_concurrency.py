"""Issue #7401：只读路径不得被进程级 db_lock 串行化（/api/issues/mine 并发守护）。"""
import os
import sqlite3
import sys
import threading

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))


def test_two_readers_enter_without_serializing(tmp_path):
    """两条线程必须能同时持有只读游标，且连接按运行时 ``DEVOPS_DB_PATH`` 打开。

    运行期把 ``DEVOPS_DB_PATH`` 指向另一个库后读端仍须连新库——旧实现按 import
    期定型的 ``session_manager._db_path`` 建连，换库后读旧文件。这里用独立临时库
    锁住这条口径，同时用屏障证明两条读游标不互相排队。
    """
    from src.domains.runtime.db_read import runtime_read
    from src.domains.runtime.routes.issues import _rt_db

    db_path = os.path.abspath(str(tmp_path / "runtime_read.db"))
    sqlite3.connect(db_path).close()  # 独立库文件，证明读端跟随 env 而非旧快照
    previous = os.environ.get("DEVOPS_DB_PATH")
    os.environ["DEVOPS_DB_PATH"] = db_path
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _read():
        try:
            with runtime_read(_rt_db) as c:
                main = c.execute("PRAGMA database_list").fetchone()
                assert os.path.abspath(main[2]) == db_path, (main[2], db_path)
                barrier.wait(timeout=3)
        except BaseException as e:  # noqa: BLE001 - 收集线程内失败回主线程断言
            errors.append(e)

    threads = [threading.Thread(target=_read) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert not errors, errors
    finally:
        if previous is None:
            os.environ.pop("DEVOPS_DB_PATH", None)
        else:
            os.environ["DEVOPS_DB_PATH"] = previous