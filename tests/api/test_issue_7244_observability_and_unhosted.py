"""Issue #7244：`/api/scenes/with-pipeline` 500 无应用侧日志的两条不变量。

- 失败语义可判别：非托管仓库（managed_repos 无记录）返回 403 ``unhosted``，不再带着
  未托管 repo_key 走查询（原 200/500 分叉无法解释「场景页失败」）。
- 5xx 记录恰一条：同一次请求「access-log status=500」与全局 handler 的 ``API error``
  各恰 1 条（request_id 一致）；request-log 中间件装配幂等，入口二次安装不得叠加第二层。
- 启动自检：装配结果落启动日志，并在 ``/healthz`` 暴露布尔位。

端到端口径：用真实入口装配链 ``build_app`` + 入口 re-install 建应用，从 HTTP 面断言。
"""
import logging

import pytest
from fastapi.testclient import TestClient

_LOG = "devops-bot"
UNHOSTED = "issue7244-unmanaged/repo"
MANAGED = "gitcode:issue7244-managed/repo"
BOOM_PATH = "/api/scenes/with-pipeline-issue7244-boom"


def _assembled_app(service: str = "issue-7244-test"):
    """按真实入口链装配：build_app 已装 request-log + handlers，入口再装一次。"""
    from src.api.exception_handlers import install_exception_handlers
    from src.api.middleware import install_request_middleware
    from src.api.server_common import build_app

    app = build_app(service, "0.0")
    install_request_middleware(app)
    install_exception_handlers(app)
    return app


def _scenes_app():
    """装配 scenes 路由，并按 JWT 通道（可被 hosted 守卫约束）注入用户。"""
    from src.api.deps import get_current_user_or_api_key
    from src.domains.mgmt.routes import scenes

    app = _assembled_app("issue-7244-scenes")
    app.include_router(scenes.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u-7244", "auth_type": "jwt"}
    return app


@pytest.fixture
def managed_repo():
    """登记一个已托管仓库并播种其仓内场景。"""
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (MANAGED,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name)"
            " VALUES (?, ?, ?, ?)",
            (MANAGED, "issue7244-managed", "repo", "issue7244-managed/repo"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos "
            "(user_id, repo_key, owner, name, is_join, is_admin) "
            "VALUES (?, ?, ?, ?, 1, 1)",
            ("u-7244", MANAGED, "issue7244-managed", "repo"))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (MANAGED,))
        for i in range(3):
            c.execute(
                "INSERT INTO devops_pipeline_scene"
                " (scene_id, name, display_name, repo_key, nodes_json, is_active)"
                " VALUES (?, ?, ?, ?, '[]', 1)",
                (f"i7244-{i}", f"scene-{i}", f"scene-{i}", MANAGED))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (MANAGED,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", ("u-7244", MANAGED))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (MANAGED,))
        db.commit()


def test_install_request_middleware_is_idempotent():
    """入口二次安装不得叠加第二个 request-log 中间件（否则 5xx 被计两次）。"""
    from src.api.middleware import install_request_middleware

    app = _assembled_app()
    before = [m.cls.__name__ for m in app.user_middleware]
    install_request_middleware(app)
    assert [m.cls.__name__ for m in app.user_middleware] == before


def test_5xx_records_one_access_log_and_one_api_error(caplog):
    """注入异常：access-log status=500 与 API error 各恰 1 条，request_id 一致。"""
    app = _assembled_app()

    @app.get(BOOM_PATH)
    async def _boom():
        raise RuntimeError("kaboom-7244")

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get(BOOM_PATH, headers={"X-Request-ID": "rid-7244"})

    assert resp.status_code == 500
    assert resp.headers.get("X-Request-ID") == "rid-7244"
    body = resp.json()
    assert body["code"] == 500 and body["request_id"] == "rid-7244"

    errors = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
    access = [m for m in errors if "status=500" in m and BOOM_PATH in m]
    api = [m for m in errors if f"API error ({BOOM_PATH})" in m]
    assert len(access) == 1, errors
    assert len(api) == 1, errors
    assert "exc_type=RuntimeError" in api[0]
    assert "request_id=rid-7244" in api[0]


def test_startup_log_declares_install_state(caplog):
    with caplog.at_level(logging.INFO, logger=_LOG):
        _assembled_app()
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "observability install selfcheck" in text
    assert "request_log_middleware=True" in text
    assert "exception_handlers=True" in text


def test_healthz_exposes_install_flags():
    from src.api.server_common import attach_health

    app = _assembled_app()
    attach_health(app, service_name="server", readiness=True)
    with TestClient(app) as client:
        resp = client.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["observability_install"] == {
        "request_log_middleware": True, "exception_handlers": True}
    assert body["checks"]["observability_install"] == "ok"


def test_healthz_flags_missing_when_assembly_incomplete():
    """未装 request-log 中间件时自检位必须报 missing（巡检可发现漏装）。"""
    from fastapi import FastAPI

    from src.api.server_common import attach_health

    app = FastAPI()
    attach_health(app, service_name="bare", readiness=True)
    with TestClient(app) as client:
        resp = client.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})

    body = resp.json()
    assert body["observability_install"] == {
        "request_log_middleware": False, "exception_handlers": False}
    assert body["checks"]["observability_install"].startswith("missing:")
    assert body["status"] == "degraded"


def test_unmanaged_repo_returns_403_unhosted():
    app = _scenes_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/scenes/with-pipeline",
                          params={"repo": UNHOSTED, "page": 1, "page_size": 20})

    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert detail["code"] == "unhosted"
    assert detail["host_required"] is True
    assert detail["repo"] == UNHOSTED


def test_managed_repo_returns_200_with_total(managed_repo):
    app = _scenes_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/scenes/with-pipeline",
                          params={"repo": "issue7244-managed/repo",
                                  "page": 1, "page_size": 20})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert len(body["scenes"]) == 3


def test_session_token_channel_not_gated_by_hosting_guard():
    """session_token 的 403 语义由作用域校验独占，hosting 守卫不掺和。"""
    from src.api.deps import get_current_user_or_api_key
    from src.domains.mgmt.routes import scenes

    app = _assembled_app("issue-7244-session")
    app.include_router(scenes.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u-7244", "auth_type": "session_token",
        "repo_key": "gitcode:issue7244-session/unmanaged"}

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/scenes/with-pipeline")

    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0