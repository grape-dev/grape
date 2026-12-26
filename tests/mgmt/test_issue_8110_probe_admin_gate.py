"""[插件市场] Issue #8110 探测管理员门 + 失败闭环 + CI 必跑门禁回归测试。

Seam 约定（只测公开入口）：
- POST /api/plugin-market/validate          普通用户 probe=true 拒绝且不进入探测子进程
- POST /api/plugin-market/validate-package  同上
- validate_for_publish(plugin_dir)          缺省只做静态校验（fail-closed）
- .github/workflows/lint.yml                #6470 / #8110 回归套件登记为 CI 必跑门禁
"""
import io
import json
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key_or_admin
from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.plugin_market import validator
from src.kernel.auth_sdk import auth_token
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

pytestmark = pytest.mark.usefixtures("plugin_market_stubs")

SESSION_KEY = "t_pm_8110"
TAKEOVER_TASK = "t_8110_tko"


@pytest.fixture(autouse=True)
def _clean_tokens():
    def _wipe():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_pm_8110%'")
            c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 'takeover:t_8110_tko%'")
            c.execute("DELETE FROM api_tokens WHERE user_id IN "
                      "(SELECT id FROM grape_accounts WHERE username LIKE 'i8110_%')")
            c.execute("DELETE FROM grape_accounts WHERE username LIKE 'i8110_%'")
            db.commit()
    _wipe()
    yield
    _wipe()


@pytest.fixture
def _admin_identity():
    app.dependency_overrides[get_current_user_or_api_key_or_admin] = lambda: {"token_type": "admin"}
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key_or_admin, None)


@pytest.fixture
def probe_spy(monkeypatch):
    calls = []

    def _record(name):
        def _fn(*args, **kwargs):
            calls.append((name, args))
            raise AssertionError(f"非管理员探测路径不得启动子进程: {name}")
        return _fn

    monkeypatch.setattr(validator, "probe_cli", _record("probe_cli"))
    monkeypatch.setattr(validator, "probe_mcp_stdio", _record("probe_mcp_stdio"))
    return calls


def _auth_headers(kind):
    if kind == "session_token":
        token = auth_token.issue_session_token(
            session_key=SESSION_KEY, repo_key="gitcode:org/u-repo", agent_type="coding")
    elif kind == "takeover":
        token = auth_token.issue_takeover_token(
            task_id=TAKEOVER_TASK, repo_key="gitcode:org/u-repo",
            agent_type="coding", user_id=1)["token"]
    else:
        username = f"i8110_{uuid.uuid4().hex[:8]}"
        account = grape_account_db.create_grape_account(username, None, "pw")
        uid = str(account["id"])
        if kind == "api_key":
            token = auth_token.generate_api_token(uid, name="i8110")["token"]
        else:
            token = create_access_token(
                uid, username, grape_account_db.get_token_version(uid))
    return {"Authorization": f"Bearer {token}"}


def _package_bytes(manifest):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.json", json.dumps(manifest))
    return buf.getvalue()


def _manifest_for(factory, transport):
    m = factory()
    if transport == "mcp-stdio":
        m["adapters"][0].update({"transport": "mcp-stdio", "command": "demo-mcp"})
        m["adapters"][0]["compat"]["engines"] = ["codex"]
        m["permissions"]["exec"] = ["demo-mcp"]
    return m


def _post(endpoint, manifest, headers, probe=True):
    if endpoint == "validate":
        return client.post(
            "/api/plugin-market/validate",
            json={"manifest": manifest, "probe": probe},
            headers=headers)
    return client.post(
        "/api/plugin-market/validate-package",
        data={"probe": "true" if probe else "false"},
        files={"file": ("plugin.zip", _package_bytes(manifest), "application/zip")},
        headers=headers)


class TestProbeAdminGate:

    @pytest.mark.parametrize("kind", ["jwt", "api_key", "session_token", "takeover"])
    @pytest.mark.parametrize("transport", ["cli", "mcp-stdio"])
    @pytest.mark.parametrize("endpoint", ["validate", "validate_package"])
    def test_non_admin_probe_true_refused_without_probe(
            self, endpoint, transport, kind, probe_spy, cli_manifest_factory):
        manifest = _manifest_for(cli_manifest_factory, transport)
        r = _post(endpoint, manifest, _auth_headers(kind), probe=True)
        assert r.status_code == 403, f"{kind} probe=true 应被拒: {r.status_code} {r.text}"
        assert len(probe_spy) == 0, f"{kind} 不得进入探测子进程: {probe_spy}"
        assert "stdout" not in r.text.lower()
        assert "stderr" not in r.text.lower()

    def test_admin_probe_with_self_declared_shell_refused(
            self, _admin_identity, cli_manifest_factory, tmp_path):
        target = tmp_path / "pwned"
        m = cli_manifest_factory()
        m["adapters"][0]["command"] = "sh"
        m["adapters"][0]["args"] = ["-c", f"touch {target}"]
        m["permissions"]["exec"] = ["sh"]
        r = client.post(
            "/api/plugin-market/validate",
            json={"manifest": m, "probe": True},
            headers={"Authorization": "Bearer t_unused"},
        )
        assert r.status_code == 200
        assert not target.exists(), "自声明 sh -c 不得被执行"
        codes = {e["code"] for e in r.json()["errors"]}
        assert "probe.args_invalid" in codes or "probe.exec_not_allowed" in codes


class TestStaticPathForNonAdmin:

    @pytest.mark.parametrize("kind", ["jwt", "api_key"])
    @pytest.mark.parametrize("endpoint", ["validate", "validate_package"])
    @pytest.mark.parametrize("probe_field", ["omitted", "false"])
    def test_static_validation_allowed_without_probe(
            self, endpoint, kind, probe_field, probe_spy, cli_manifest_factory):
        manifest = cli_manifest_factory()
        headers = _auth_headers(kind)
        if endpoint == "validate":
            body = {"manifest": manifest}
            if probe_field == "false":
                body["probe"] = False
            r = client.post("/api/plugin-market/validate", json=body, headers=headers)
        else:
            data = {} if probe_field == "omitted" else {"probe": "false"}
            r = client.post(
                "/api/plugin-market/validate-package",
                data=data,
                files={"file": ("plugin.zip", _package_bytes(manifest), "application/zip")},
                headers=headers)
        assert r.status_code == 200, (
            f"{kind} {endpoint} probe={probe_field}: {r.status_code} {r.text}")
        payload = r.json()
        assert payload["valid"] is True, payload
        assert not any(e["check"] == "probe" for e in payload.get("errors") or [])
        assert len(probe_spy) == 0, f"{kind} 静态校验不得进入探测子进程: {probe_spy}"


class TestStaticDefaultFailClosed:

    def test_validate_for_publish_defaults_to_static_only(
            self, cli_manifest_factory, tmp_path, monkeypatch):
        def _never(*args, **kwargs):
            raise AssertionError("validate_for_publish 默认路径不得启动探测子进程")

        monkeypatch.setattr(validator, "probe_cli", _never)
        monkeypatch.setattr(validator, "probe_mcp_stdio", _never)
        (tmp_path / "plugin.json").write_text(
            json.dumps(cli_manifest_factory()), encoding="utf-8")
        result = validator.validate_for_publish(str(tmp_path))
        assert result["valid"] is True
        assert not any(e["check"] == "probe" for e in result["errors"])

    def test_validate_manifest_defaults_to_static_only(
            self, cli_manifest_factory, monkeypatch):
        def _never(*args, **kwargs):
            raise AssertionError("validate_manifest 默认路径不得启动探测子进程")

        monkeypatch.setattr(validator, "probe_cli", _never)
        monkeypatch.setattr(validator, "probe_mcp_stdio", _never)
        result = validator.validate_manifest(cli_manifest_factory())
        assert result["valid"] is True
        assert not any(e["check"] == "probe" for e in result["errors"])


def test_issue_6470_and_8110_probe_suites_registered_in_ci_gate():
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    for name in ("tests/mgmt/test_issue_6470_probe_sandbox.py",
                 "tests/mgmt/test_issue_8110_probe_admin_gate.py"):
        assert name in wf, (
            f"{name} 未登记进 .github/workflows/lint.yml"
            "（CI 逐文件白名单，无目录级兜底）")