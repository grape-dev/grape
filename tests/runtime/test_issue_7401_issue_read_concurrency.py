import os
import sqlite3
import sys
import threading

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))


def test_two_readers_enter_without_serializing(tmp_path):
    from src.domains.runtime.db_read import runtime_read
    from src.domains.runtime.routes.issues import _rt_db

    db_path = os.path.abspath(str(tmp_path / "runtime_read.db"))
    sqlite3.connect(db_path).close()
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
        except BaseException as e:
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
