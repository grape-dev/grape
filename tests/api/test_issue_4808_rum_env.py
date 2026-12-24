"""Issue #4808：shell 渲染注入 RUM 环境/版本（`app_environment`/`app_version` 不再恒 dev）。

缺陷形态：`shell/js/faro.js` 从 `<meta name="grape-env">` 与
`documentElement[data-version]` 读环境/版本，服务端从未注入，生产事件因此恒为
`app_environment=dev` + `app_version=dev`。

用例打的是真实服务路径（`GET /` → `attach_frontend` 的 SPA 响应），断言落在返回的
HTML 上：注入这段逻辑一旦从渲染链路上掉线，这里必红。
"""
from pathlib import Path, PurePosixPath

import json

import pytest
from fastapi.testclient import TestClient

from src.api import frontend_rum
from src.kernel import security_config

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src/api/frontend/shell/index.html"

PUBLIC_HOST = "www.grapedev.cn"


@pytest.fixture()
def client():
    from src.api.main import app
    return TestClient(app)


def _set_env(monkeypatch, production: bool):
    monkeypatch.setattr(security_config, "get_env",
                        lambda: "production" if production else "development")


def _body(client, host: str) -> str:
    resp = client.get("/", headers={"host": host})
    assert resp.status_code == 200
    return resp.text


def test_production_shell_carries_environment_and_version(client, monkeypatch):
    _set_env(monkeypatch, production=True)
    monkeypatch.setenv("GRAPE_VERSION", "v2026.12.17")

    body = _body(client, PUBLIC_HOST)

    assert '<meta name="grape-env" content="prod">' in body
    assert 'data-version="v2026.12.17"' in body


def test_shell_window_version_matches_data_version(client, monkeypatch):
    _set_env(monkeypatch, production=True)
    monkeypatch.setenv("GRAPE_VERSION", "v2026.12.17")

    body = _body(client, PUBLIC_HOST)

    assert "window.GRAPE_VERSION='v2026.12.17';" in body
    assert 'data-version="v2026.12.17"' in body


def test_local_request_is_labelled_local_even_in_production(client, monkeypatch):
    _set_env(monkeypatch, production=True)

    body = _body(client, "localhost:38081")

    assert '<meta name="grape-env" content="local">' in body


def test_ipv6_loopback_request_is_labelled_local(client, monkeypatch):
    _set_env(monkeypatch, production=True)

    body = _body(client, "[::1]:38081")

    assert '<meta name="grape-env" content="local">' in body


def test_non_production_shell_reports_dev(client, monkeypatch):
    _set_env(monkeypatch, production=False)

    body = _body(client, PUBLIC_HOST)

    assert '<meta name="grape-env" content="dev">' in body


def test_version_prefers_release_tag_over_commit(monkeypatch):
    monkeypatch.setenv("GRAPE_VERSION", "v2.2.0")
    monkeypatch.setenv("GIT_COMMIT", "bb7b4cd")

    assert frontend_rum.app_version() == "v2.2.0"


def test_version_falls_back_to_commit_without_release_tag(monkeypatch):
    monkeypatch.delenv("GRAPE_VERSION", raising=False)
    monkeypatch.setenv("GIT_COMMIT", "bb7b4cd")

    assert frontend_rum.app_version() == "bb7b4cd"


def test_injection_is_idempotent():
    once = frontend_rum.apply_rum_env(INDEX.read_text(encoding="utf-8"), PUBLIC_HOST)

    assert frontend_rum.apply_rum_env(once, "localhost") == once


class _FakeDistribution:
    def __init__(self, version, files=(), top_level="", direct_url=None):
        self.version = version
        self.files = list(files)
        self._top_level = top_level
        self._direct_url = direct_url

    def read_text(self, name):
        if name == "top_level.txt":
            return self._top_level
        if name == "direct_url.json":
            return self._direct_url
        return None


@pytest.fixture()
def clear_version_cache():
    frontend_rum._installed_version.cache_clear()
    yield
    frontend_rum._installed_version.cache_clear()


def _no_version_env(monkeypatch):
    monkeypatch.delenv("GRAPE_VERSION", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)


def test_installed_version_rejects_unrelated_same_name_distribution(
        monkeypatch, clear_version_cache):
    import importlib.metadata as metadata

    dist = _FakeDistribution("0.3.3", files=[PurePosixPath("bin/grape")])
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)
    _no_version_env(monkeypatch)

    assert frontend_rum.app_version() == "unknown"


def test_installed_version_uses_engine_distribution(
        monkeypatch, clear_version_cache):
    import importlib.metadata as metadata

    dist = _FakeDistribution("2.2.0", files=[PurePosixPath("src/api/frontend_rum.py")])
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)
    _no_version_env(monkeypatch)

    assert frontend_rum.app_version() == "2.2.0"


def test_installed_version_rejects_same_name_distribution_with_src_top_level(
        monkeypatch, clear_version_cache):
    """同名 CLI 分发也声明 ``top_level=src``，只认「含 src」会取到与部署无关的版本。"""
    import importlib.metadata as metadata

    dist = _FakeDistribution(
        "0.3.3",
        files=[PurePosixPath("bin/grape"), PurePosixPath("src/cli.py")],
        top_level="src",
        direct_url='{"url": "https://gitcode.com/grape-dev/grape-cli.git",'
                   ' "vcs_info": {"vcs": "git", "commit_id": "48a08d1"}}',
    )
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)
    _no_version_env(monkeypatch)

    assert frontend_rum.app_version() == "unknown"


def _editable_direct_url(root: Path) -> str:
    return json.dumps({"dir_info": {"editable": True},
                       "url": root.as_uri()})


def test_installed_version_accepts_editable_engine_install(
        monkeypatch, clear_version_cache):
    """``COPY pyproject.toml`` + ``pip install -e '.[all]'`` 的镜像形态：分发 files 只有
    ``__editable__.grape-*.pth`` 与 dist-info，归属只能靠 direct_url 的可编辑本地路径
    下存在本仓独有载体来认。"""
    import importlib.metadata as metadata

    dist = _FakeDistribution(
        "2.2.0",
        files=[PurePosixPath("__editable__.grape-2.2.0.pth"),
               PurePosixPath("grape-2.2.0.dist-info/METADATA")],
        direct_url=_editable_direct_url(ROOT),
    )
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)
    _no_version_env(monkeypatch)

    assert frontend_rum.app_version() == "2.2.0"


def test_installed_version_rejects_editable_install_of_other_repo(
        monkeypatch, clear_version_cache, tmp_path):
    """同名 CLI 仓也可编辑安装：本地路径下没有本仓独有载体，回落 ``unknown``。"""
    import importlib.metadata as metadata

    dist = _FakeDistribution(
        "0.3.3",
        files=[PurePosixPath("__editable__.grape-0.3.3.pth")],
        direct_url=_editable_direct_url(tmp_path),
    )
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)
    _no_version_env(monkeypatch)

    assert frontend_rum.app_version() == "unknown"


@pytest.mark.parametrize("path", ["/", "/en", "/register", "/forgot", "/some/deep/route"])
def test_every_shell_route_labels_loopback_request_local(client, monkeypatch, path):
    """任一条壳体路由漏传请求主机名，该路由就会把本机访问报成 prod。"""
    _set_env(monkeypatch, production=True)

    resp = client.get(path, headers={"host": "localhost:38081"})

    assert resp.status_code == 200
    assert '<meta name="grape-env" content="local">' in resp.text
