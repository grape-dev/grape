import os
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_SPLIT_ONLY = {
    "browser_callback_url": "https://grape.example.com",
    "worker_connect_url": "https://worker.grape.example.com",
}


class TestConfiguredSplit:

    def test_split_only_counts_as_configured(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured
        with patch("src.kernel.config.read_server_config", return_value=dict(_SPLIT_ONLY)), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            assert is_server_base_url_configured() is True

    def test_warning_empty_when_split_only(self):
        from src.domains.mgmt.user.db import get_server_base_url_warning
        with patch("src.kernel.config.read_server_config", return_value=dict(_SPLIT_ONLY)), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            assert get_server_base_url_warning() == ""

    def test_warning_empty_via_meta_split_only(self):
        from src.domains.mgmt.user.db import get_server_base_url_warning
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value",
                   side_effect=lambda k: _SPLIT_ONLY.get(k, "")):
            assert get_server_base_url_warning() == ""

    def test_browser_face_loopback_still_warns(self):
        from src.domains.mgmt.user.db import get_server_base_url_warning
        with patch("src.kernel.config.read_server_config",
                   return_value={"browser_callback_url": "http://localhost:3000",
                                 "worker_connect_url": "https://worker.grape.example.com"}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            w = get_server_base_url_warning()
            assert "browser_callback_url" in w
            assert "回环" in w or "localhost" in w

    def test_worker_face_loopback_still_warns(self):
        from src.domains.mgmt.user.db import get_server_base_url_warning
        with patch("src.kernel.config.read_server_config",
                   return_value={"browser_callback_url": "https://grape.example.com",
                                 "worker_connect_url": "http://127.0.0.1:3000"}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            w = get_server_base_url_warning()
            assert "worker_connect_url" in w

    def test_all_unconfigured_still_warns(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured, get_server_base_url_warning
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            assert is_server_base_url_configured() is False
            w = get_server_base_url_warning()
            assert "未配置" in w or "server_base_url" in w

    def test_legacy_loopback_without_split_still_warns(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured, get_server_base_url_warning
        with patch("src.kernel.config.read_server_config",
                   return_value={"server_base_url": "http://localhost:3000"}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            assert is_server_base_url_configured() is False
            w = get_server_base_url_warning()
            assert "回环" in w or "localhost" in w


class TestHealthSplitConfigured:

    def test_health_no_false_warning_when_split_only(self):
        from fastapi.testclient import TestClient
        from src.domains.insight.routes.health import router
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        with patch("src.kernel.config.read_server_config", return_value=dict(_SPLIT_ONLY)), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            data = client.get("/api/health").json()
        assert data["server_base_url_configured"] is True
        assert data["server_base_url_warning"] == ""
        assert data["browser_callback_url"] == "https://grape.example.com"
        assert data["worker_connect_url"] == "https://worker.grape.example.com"

    def test_health_warns_when_all_unconfigured(self):
        from fastapi.testclient import TestClient
        from src.domains.insight.routes.health import router
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            data = client.get("/api/health").json()
        assert data["server_base_url_configured"] is False
        assert data["server_base_url_warning"]


class TestRuntimeServerUrlWorkerFace:

    def test_runtime_server_url_uses_worker_connect(self):
        src = _src_text("src/domains/runtime/routes/runtime.py")
        assert "get_worker_connect_url" in src
        assert "def _server_url" in src

    def test_runtime_server_url_value(self):
        from src.domains.runtime.routes.runtime import _server_url
        with patch("src.kernel.config.read_server_config",
                   return_value={"worker_connect_url": "https://worker.grape.example.com",
                                 "server_base_url": "https://grape.example.com"}):
            assert _server_url() == "https://worker.grape.example.com"


def _src_text(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()
