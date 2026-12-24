import importlib
import pytest


_PROXIES = [
    ("src.domains.runtime.engine.service", "_DomainDbProxy"),
    ("src.domains.runtime.issues_center", "_DomainDbProxy"),
    ("src.domains.runtime.pipeline.event_pipeline", "_DomainDbProxy"),
    ("src.domains.runtime.routes.issues", "_DomainDbProxy"),
]


class _RecordingMain:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, *a, **kw):
        return self

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.mark.parametrize("module_path,cls_name", _PROXIES)
def test_commit_reaches_thread_local_connection_in_runtime_process(monkeypatch, module_path, cls_name):
    mod = importlib.import_module(module_path)
    from src.kernel import db_registry, session_manager

    rec = _RecordingMain()
    monkeypatch.setattr(db_registry, "current_domain", lambda: "runtime")
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda _d: True)
    monkeypatch.setattr(session_manager, "db", rec)

    proxy = getattr(mod, cls_name)()
    proxy.commit()
    assert rec.commits == 1, f"{module_path}: 假提交会导致 enqueue 的行不可见"
    proxy.rollback()
    assert rec.rollbacks == 1
