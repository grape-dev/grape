import threading


class MockCursor:
    def __init__(self, db):
        self._db = db
        self.queries = []
        self._rows = []
        self.rowcount = 0
        self.description = []

    def execute(self, sql, params=()):
        self.queries.append((sql, tuple(params or ())))
        handler = self._db._match(sql)
        if handler is not None:
            self._rows = list(handler(sql, params or ()))
            self.rowcount = len(self._rows)
        else:
            self._rows = []
            self.rowcount = 0
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class MockDB:

    def __init__(self):
        self._handlers = []
        self.lock = threading.RLock()
        self._cursor = MockCursor(self)
        self.committed = 0

    def _match(self, sql):
        for sub, handler in self._handlers:
            if sub in sql:
                return handler
        return None

    def register(self, pattern, rows):
        handler = rows if callable(rows) else lambda sql, params: rows
        self._handlers.append((pattern, handler))
        return self

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed += 1

    def execute(self, sql, params=()):
        return self._cursor.execute(sql, params)


def install_mock_db(monkeypatch, mock_db):
    import importlib
    target_modules = [
        "src.kernel.session_manager",
        "src.api.session_store",
        "src.domains.runtime.pipeline.event_pipeline",
        "src.domains.runtime.event_store",
        "src.domains.mgmt.routes.feishu_onboard",
        "src.domains.mgmt.routes.grape_auth",
        "src.domains.mgmt.user.db",
        "src.domains.mgmt.auth.grape_account_db",
    ]
    for mod_name in target_modules:
        mod = importlib.import_module(mod_name)
        if hasattr(mod, "db"):
            monkeypatch.setattr(mod, "db", mock_db, raising=True)
        if hasattr(mod, "db_lock"):
            monkeypatch.setattr(mod, "db_lock", mock_db.lock, raising=True)
    return mock_db



def sqlite_now_rows(sql, params):
    import time
    return [(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),)]


def pragma_index_list_issue(sql, params):
    return [(0, "idx_tasks_repo_issue", 1), (0, "idx_tasks_user_status", 0)]
