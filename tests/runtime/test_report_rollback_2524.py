

class _BoomCursor:

    def __init__(self, boom: bool):
        self._boom = boom

    def execute(self, sql, params=None):
        if self._boom and "INSERT INTO task_messages" in sql:
            raise Exception("(1205, 'Lock wait timeout exceeded; try restarting transaction')")
        return self

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []


class _FakeDb:
    def __init__(self, boom: bool):
        self._boom = boom
        self.rolled_back = 0
        self.committed = 0

    def cursor(self, *a, **kw):
        return _BoomCursor(self._boom)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1


def _fake_task():
    return {"repo_key": "gitcode:o/r", "event_seq": 0, "agent_type": "vod", "issue_id": ""}


def test_report_messages_rolls_back_when_insert_fails(monkeypatch):
    from src.domains.runtime.engine import service

    db = _FakeDb(boom=True)
    monkeypatch.setattr(service, "_rt_db", db)
    monkeypatch.setattr(service, "get_task", lambda _tid: _fake_task())

    receipt = service.report_messages("t_rollback", [{"type": "text", "data": "x"}])

    assert receipt == {}, "半批失败不得返回成功回执"
    assert db.rolled_back >= 1, "异常路径必须 rollback，否则行锁挂在线程级连接上"


def test_report_messages_commits_on_success(monkeypatch):
    from src.domains.runtime.engine import service

    db = _FakeDb(boom=False)
    monkeypatch.setattr(service, "_rt_db", db)
    monkeypatch.setattr(service, "get_task", lambda _tid: _fake_task())

    receipt = service.report_messages("t_commit", [{"type": "text", "data": "x"}])

    assert receipt and receipt.get("count") == 1
    assert db.committed >= 1
    assert db.rolled_back == 0
