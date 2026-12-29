import io
import json
import os
import zipfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.main import app
from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
init_database()

client = TestClient(app)

pytestmark = pytest.mark.usefixtures("plugin_market_stubs")


def _token():
    return auth_token.issue_session_token(
        session_key="t_pm_validate", repo_key="gitcode:org/u-repo", agent_type="coding")


@pytest.fixture(autouse=True)
def _clean_tokens():
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_pm_%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_pm_%'")
        db.commit()


def _post_validate(manifest, token=None):
    return client.post(
        "/api/plugin-market/validate",
        json={"manifest": manifest},
        headers={"Authorization": f"Bearer {token or _token()}"})


def _zip_bytes(manifest, extra_files=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.json", json.dumps(manifest))
        for name, content in (extra_files or {"bin/run.sh": "#!/bin/sh\necho ok\n"}).items():
            zf.writestr(name, content)
    return buf.getvalue()


def _post_package(manifest, extra_files=None, token=None):
    return client.post(
        "/api/plugin-market/validate-package",
        files={"file": ("plugin.zip", _zip_bytes(manifest, extra_files), "application/zip")},
        headers={"Authorization": f"Bearer {token or _token()}"})


@pytest.fixture
def _admin_identity():
    """管理台身份覆盖：probe 路由的管理员闸门接受 token_type=admin。

    普通用户身份沿用真实 `tk_` 会话 token 用例（见 TestProbeRequiresAdmin 的 403 路径）。
    """
    from src.api.deps import get_current_user_or_api_key_or_admin

    app.dependency_overrides[get_current_user_or_api_key_or_admin] = lambda: {"token_type": "admin"}
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key_or_admin, None)


class TestAuth:
    def test_validate_requires_auth(self):
        assert client.post("/api/plugin-market/validate", json={"manifest": {}}).status_code == 401

    def test_validate_package_requires_auth(self):
        assert client.post("/api/plugin-market/validate-package").status_code == 401


class TestManifestGate:
    def test_valid_manifest_passes(self):
        r = _post_validate(self._manifest_factory())
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is True
        assert body["errors"] == []

    def test_probe_true_without_exec_whitelist_refused(self, _admin_identity):
        # 安全门禁：probe=true 会以子进程真实执行 command；exec 白名单未声明必须拒绝而非执行。
        # probe 已限管理员，本用例以管理员身份越过过渡期闸门验证探测层拒绝语义。
        m = self._manifest_factory()
        m.pop("permissions")
        r = client.post(
            "/api/plugin-market/validate",
            json={"manifest": m, "probe": True},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is False
        assert any(e["check"] == "probe" and e["code"] == "probe.exec_whitelist" for e in body["errors"])
        assert all(e["code"] != "probe.invalid" for e in body["errors"])

    def test_invalid_manifest_reports_field_paths(self):
        m = self._manifest_factory()
        m["version"] = "v1"
        r = _post_validate(m)
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is False
        assert any("version" in e["path"] and e["hint"] for e in body["errors"])

    def test_missing_manifest_field_rejected(self):
        r = _post_validate({"name": "x"})
        assert r.status_code == 200
        assert r.json()["valid"] is False


class TestPackageGate:
    def test_text_only_package_passes(self):
        r = _post_package(self._manifest_factory())
        assert r.status_code == 200
        assert r.json()["valid"] is True

    def test_binary_in_package_rejected_with_path(self):
        r = _post_package(self._manifest_factory(), extra_files={"bin/evil": b"\x7fELFjunk"})
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is False
        assert any(e["check"] == "binary" and "bin/evil" in e["path"] for e in body["errors"])

    def test_broken_zip_400(self):
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", b"not a zip", "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 400

    def test_package_without_manifest_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("README.md", "no manifest here")
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is False
        assert any("plugin.json" in e["reason"] for e in body["errors"])

    def test_zip_bomb_total_extract_size_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("plugin.json", json.dumps(self._manifest_factory()))
            zf.writestr("blob1.txt", b"0" * (60 * 1024 * 1024))
            zf.writestr("blob2.txt", b"0" * (60 * 1024 * 1024))
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 400
        assert "解压后总大小" in r.json()["detail"]["message"]

    def test_oversized_package_rejected_413(self):
        oversized = b"0" * (50 * 1024 * 1024 + 1)
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", oversized, "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 413
        assert "大小上限" in r.json()["detail"]["message"]

    @pytest.mark.parametrize("entry_name", ["../evil.txt", "/tmp/evil.txt", "a/../../evil.txt"])
    def test_unsafe_path_entries_rejected(self, entry_name):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.json", json.dumps(self._manifest_factory()))
            zf.writestr(entry_name, "junk")
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 400

    def test_symlink_entry_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.json", json.dumps(self._manifest_factory()))
            info = zipfile.ZipInfo("link")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "/etc/passwd")
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 400

    def test_entry_count_limit_rejected(self, monkeypatch):
        from src.domains.mgmt.routes import plugin_market as pm

        testzip_calls = []

        def _testzip_spy(self):
            testzip_calls.append(1)
            return None

        monkeypatch.setattr(zipfile.ZipFile, "testzip", _testzip_spy)
        monkeypatch.setattr(pm, "MAX_PACKAGE_ENTRIES", 2)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.json", json.dumps(self._manifest_factory()))
            zf.writestr("a.txt", "a")
            zf.writestr("b.txt", "b")
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 400
        assert "条目数" in r.json()["detail"]["message"]
        assert testzip_calls == []

    def test_high_compression_text_package_accepted(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("plugin.json", json.dumps(self._manifest_factory()))
            zf.writestr("big.txt", b"0" * (2 * 1024 * 1024))
        r = client.post(
            "/api/plugin-market/validate-package",
            files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 200
        assert r.json()["valid"] is True

    def test_same_malicious_zip_rejected_by_market_and_plugin_upload(self):
        manifest = self._manifest_factory()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.json", json.dumps(manifest))
            zf.writestr("evil-plugin/manifest.json", json.dumps(manifest))
            zf.writestr("../evil.txt", "junk")
        payload = buf.getvalue()
        files = {"file": ("evil.zip", payload, "application/zip")}
        headers = {"Authorization": f"Bearer {_token()}"}
        r_market = client.post(
            "/api/plugin-market/validate-package", files=files, headers=headers)
        r_upload = client.post(
            "/api/plugins/upload", files=files,
            data={"scope": "repo", "repo": "org/u-repo"}, headers=headers)
        assert r_market.status_code == 400
        assert r_upload.status_code == 400, r_upload.text
        assert r_market.json()["detail"]["error_code"] == "ZIP_UNSAFE_ENTRY"
        assert r_upload.json()["detail"]["error_code"] == "ZIP_UNSAFE_ENTRY"


class TestProbeRequiresAdmin:
    """过渡期闸门：探测会以子进程执行命令，普通用户不得开启 probe。"""

    def test_validate_probe_true_for_normal_user_403(self):
        r = client.post(
            "/api/plugin-market/validate",
            json={"manifest": self._manifest_factory(), "probe": True},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 403

    def test_validate_package_probe_true_for_normal_user_403(self):
        r = client.post(
            "/api/plugin-market/validate-package",
            data={"probe": "true"},
            files={"file": ("plugin.zip", _zip_bytes(self._manifest_factory()), "application/zip")},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 403

    def test_validate_probe_true_for_admin_reaches_probe_stage(self, _admin_identity):
        # 管理员越过过渡期闸门：请求进入校验并返回结构化报告，而非 403
        r = client.post(
            "/api/plugin-market/validate",
            json={"manifest": self._manifest_factory(), "probe": True},
            headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 200
        assert "errors" in r.json()


class TestRouteContract:
    def test_validate_package_route_is_sync_for_threadpool(self):
        import inspect

        from src.domains.mgmt.routes import plugin_market as pm

        assert inspect.iscoroutinefunction(pm.validate_plugin_package) is False
        assert inspect.iscoroutinefunction(pm.validate_plugin) is False
