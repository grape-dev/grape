import sys


class _ExplodingFinder:
    def __init__(self, blocked):
        self.blocked = set(blocked)

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.blocked:
            raise SystemExit(f"unexpected import during worker path: {fullname}")
        return None


def _block_api_servers(monkeypatch):
    for name in ("src.api.main", "src.api.grape_server"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    finder = _ExplodingFinder({"src.api.main", "src.api.grape_server"})
    monkeypatch.setattr(sys, "meta_path", [finder] + list(sys.meta_path))


def test_worker_notify_paths_do_not_import_api_servers(monkeypatch):
    _block_api_servers(monkeypatch)
    from src.domains.runtime import issues_center as ic
    from src.domains.runtime.im import engine_wiring as ew
    from src.domains.runtime.routes import im as im_routes

    class _Cursor:
        def execute(self, *args, **kwargs):
            return None

        def fetchone(self):
            return (12, "owner", "title", "conv-1")

    class _DB:
        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(ic, "_rt_db", _DB())
    monkeypatch.setattr(ic, "_get_feishu_open_id_by_user_id", lambda uid: "ou_1")
    monkeypatch.setattr(ic, "_get_feishu_open_id", lambda assignee, repo_key: "")
    monkeypatch.setattr(ic, "get_chat_config", lambda uid: {})
    monkeypatch.setattr(ew, "_feishu_api_cache", {}, raising=False)

    targets = ic._resolve_issue_notify_targets("gitcode:o/r", 1)
    assert targets["user_id"] == 12
    assert targets["conv_id"] == "conv-1"
    assert targets["open_id"] == "ou_1"
    assert targets["ctx"] is None and targets["api"] is None

    ran = []

    async def _notify():
        ran.append(1)

    ic._fire_notify_coro(_notify())
    assert ran == [1]
    assert im_routes._engine() is None
    assert "src.api.main" not in sys.modules
    assert "src.api.grape_server" not in sys.modules


def test_health_realtime_does_not_import_api_servers(monkeypatch):
    _block_api_servers(monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api import server_common
    from src.domains.runtime import public as runtime_public

    monkeypatch.setattr(server_common, "is_loopback", lambda request: True)
    monkeypatch.setattr(runtime_public, "health_task_status_counts", lambda: [])
    monkeypatch.setattr(runtime_public, "health_task_inflight_count", lambda: 0)
    monkeypatch.setattr(runtime_public, "health_runtime_rows", lambda: [])

    app = FastAPI()
    server_common.attach_health(app, readiness=True)
    response = TestClient(app).get("/health/realtime")
    assert response.status_code == 200
    assert "im" not in response.json()
    assert "src.api.main" not in sys.modules
    assert "src.api.grape_server" not in sys.modules