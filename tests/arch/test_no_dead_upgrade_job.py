"""静态守卫：控制面源码不得再出现死链 ``upgrade_worker``。

Worker 自升级由 Worker 侧 agent.py 心跳自动完成，控制面不保留升级 API。
并入 api/test_admin_worker_upgrade_removed 的路由层缺席断言（未注册 + POST/GET 404/405）。"""
from __future__ import annotations

from pathlib import Path

# 合并导入（来自并入的同族测试文件）
from fastapi.testclient import TestClient

from src.api.main import app


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
DEAD_JOB_TYPE = "upgrade_worker"


def test_no_dead_upgrade_worker_reference_in_src():
    hits: list[str] = []
    for path in SRC.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if DEAD_JOB_TYPE in text:
            hits.append(str(path.relative_to(ROOT)))
    assert not hits, (
        f"src/ 仍残留死链 job_type={DEAD_JOB_TYPE!r}: {sorted(hits)}；"
        "Worker 升级只由 agent.py 心跳自动完成")


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_worker_upgrade_removed.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

def _upgrade_paths() -> list[str]:
    return [
        str(getattr(route, "path", "") or "")
        for route in app.routes
        if "global-workers/workers/" in str(getattr(route, "path", "") or "")
        and "/upgrade" in str(getattr(route, "path", "") or "")
    ]


def test_worker_upgrade_routes_are_not_registered():
    assert _upgrade_paths() == [], f"控制面仍注册了 Worker 升级路由: {_upgrade_paths()}"


def test_worker_upgrade_post_is_404_or_405():
    client = TestClient(app)
    response = client.post("/api/admin/global-workers/workers/1/upgrade", json={})
    assert response.status_code in (404, 405), response.text


def test_worker_upgrade_get_is_404_or_405():
    client = TestClient(app)
    response = client.get(
        "/api/admin/global-workers/workers/1/upgrade/job-deadbeef")
    assert response.status_code in (404, 405), response.text
