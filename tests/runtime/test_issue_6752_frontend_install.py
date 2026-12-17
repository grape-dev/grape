"""Issue #6752: 缺少前端构建产物时页面无样式。

覆盖 installation 验收的关键口径：
- static-dist 缺失时 doctor 给出可操作告警，而不是默认通过；
- 服务返回的 /static-vue 关键资源 Content-Type 必须与文件类型一致，text/html 判为故障。
"""
import http.server
import importlib.util
import logging
import os
import threading

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_doctor():
    path = os.path.join(_PROJECT_ROOT, "scripts", "doctor.py")
    spec = importlib.util.spec_from_file_location("doctor_issue_6752", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_dist(tmp_path):
    dist = tmp_path / "src" / "api" / "frontend" / "static-dist"
    for rel, _ in _load_doctor().FRONTEND_CONTENT_TYPES:
        target = dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("body", encoding="utf-8")
    return dist


class _StaticHandler(http.server.BaseHTTPRequestHandler):
    content_types = {}

    def do_GET(self):  # noqa: N802
        body = b"body"
        content_type = self.content_types.get(self.path, "text/plain")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: D102
        pass


@pytest.fixture
def static_server():
    servers = []

    def start(content_types):
        handler = type("_Handler", (_StaticHandler,), {"content_types": content_types})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_missing_build_is_actionable_warning(tmp_path):
    result = _load_doctor().check_frontend_assets(project_root=str(tmp_path))

    assert result.status == "warn"
    assert "static-dist" in result.detail
    assert "npm ci" in result.fix and "npm run build" in result.fix


def test_html_content_type_for_assets_is_error(tmp_path, static_server):
    _make_dist(tmp_path)
    base_url = static_server({
        "/static-vue/assets/css/app.css": "text/html",
        "/static-vue/viewjs/login-view.js": "text/html",
    })

    result = _load_doctor().check_frontend_assets(
        project_root=str(tmp_path), base_url=base_url)

    assert result.status == "error"
    assert "Content-Type" in result.detail
    assert "text/html" in result.detail


def test_correct_content_types_pass(tmp_path, static_server):
    _make_dist(tmp_path)
    base_url = static_server({
        "/static-vue/assets/css/app.css": "text/css",
        "/static-vue/viewjs/login-view.js": "application/javascript",
    })

    result = _load_doctor().check_frontend_assets(
        project_root=str(tmp_path), base_url=base_url)

    assert result.status == "ok"


def test_single_process_warns_missing_build_once(tmp_path, monkeypatch, caplog):
    """单进程对同一 app 装配两次前端，缺失产物只应告警一次。"""
    from fastapi import FastAPI

    from src.api import frontend_assets, server_common, spa

    missing = str(tmp_path / "frontend" / "static-dist")
    monkeypatch.setattr(frontend_assets, "vue_dist_dir", lambda _api_dir: missing)

    app = FastAPI()
    with caplog.at_level(logging.WARNING):
        server_common.attach_frontend(app)
        spa.install_spa_routes(app)

    warnings = [
        record for record in caplog.records
        if record.levelno == logging.WARNING
        and "Vue frontend build output missing" in record.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
