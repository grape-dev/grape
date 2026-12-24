"""Issue #5430 三清单口径统一：A1 plugin.json 权威 + upload/install 兼容层。

测试 seam（公开接口，一 seam 一测试）：
- Seam A `POST /api/plugins/upload` + `GET /api/plugins/by-id/{id}`：
  zip 仅含 A1 plugin.json 时服务端机械派生 B1 manifest.json（响应 manifest_derived，
  详情 manifest 即派生 B1）；同时含两份时显式 B1 优先；仅 B1 行为不变。
- Seam B `POST /api/plugins/install` + `GET /api/plugins/{name}`：
  credentials 双形态（注册表 {key,label,required} / A1 {name,...} 及 A1 对象形态）、
  bundled_skills 双形态（A1 {name,path} / 注册表 {skill_name,...}）归一化到注册表口径。
"""
import io
import json
import os
import sys
import uuid
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)

_uid = None
_headers = {}


def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.grape_account_db import (
        create_grape_account, get_grape_account_by_username)
    uname = f"test_5430_{uuid.uuid4().hex[:8]}"
    _uid = create_grape_account(uname, "", "test123") or get_grape_account_by_username(uname)
    if not _uid:
        raise RuntimeError(f"create_grape_account({uname}) failed")
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    token = create_access_token(_uid["id"], _uid["username"], get_token_version(_uid["id"]))
    _headers = {"Authorization": f"Bearer {token}"}


def teardown_module():
    with db_lock:
        names = [r[0] for r in db.execute(
            "SELECT name FROM grape_t_plugin WHERE scope='user' AND owner_id=?",
            (str(_uid["id"]),)).fetchall()]
        db.execute("DELETE FROM grape_t_plugin WHERE scope='user' AND owner_id=?",
                   (str(_uid["id"]),))
        # repo scope 回归用例（TestRepoScopeDerivedSourceGate）清理
        names += [r[0] for r in db.execute(
            "SELECT name FROM grape_t_plugin WHERE scope='repo' "
            "AND owner_id LIKE ?", ("%i5430-repo%",)).fetchall()]
        db.execute("DELETE FROM grape_t_plugin WHERE scope='repo' "
                   "AND owner_id LIKE ?", ("%i5430-repo%",))
        for n in names:
            db.execute("DELETE FROM grape_t_plugin_registry WHERE name=?", (n,))
        db.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE 'i5430-%'")
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'i5430-%'")
        db.commit()


@pytest.fixture(autouse=True)
def _fake_storage(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    fake = storage_mod._plugin_test_fake = _make_fake_storage(storage_mod)
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    storage_mod.reset_storage()
    yield fake


def _make_fake_storage(storage_mod):
    from src.domains.runtime.storage import StorageBackend

    class FakeStorage(StorageBackend):
        def __init__(self):
            self.objects = {}
            self.deleted = []

        def backend_name(self):
            return "obs"

        def save_bytes(self, key, data):
            self.objects[key] = data
            return key

        def read_bytes(self, key):
            return self.objects.get(key)

        def read_file(self, key, local_path):
            data = self.objects.get(key)
            if data is None:
                return False
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            with open(local_path, "wb") as f:
                f.write(data)
            return True

        def save_stream(self, key, source):
            with open(source, "rb") as f:
                self.objects[key] = f.read()
            return key

        def exists(self, key):
            return key in self.objects

        def list_keys(self, prefix):
            return [k for k in self.objects if k.startswith(prefix)]

        def delete_object(self, key):
            if key in self.objects:
                self.objects.pop(key, None)
                return True
            return False

        def delete_prefix(self, prefix):
            keys = [k for k in self.objects if k.startswith(prefix)]
            for k in keys:
                self.objects.pop(k, None)
            return len(keys)

        def temporary_url(self, key, expires=300):
            return f"https://obs.test/{key}?expires={expires}"

    return FakeStorage()


def _a1_plugin_json(name: str = "i5430-a1-demo", **overrides) -> dict:
    """A1 plugin.json（creator 权威产出形态）。

    严格遵循 contracts/plugin.schema.json：顶层 additionalProperties=false，
    不含 display_name/author/category（QA 复审：旧夹具含 schema 禁止字段会
    掩盖非法 A1）；http adapter 的 compat.engines 须为全 6 引擎（schema
    allOf：cli/http/script minItems 6）。
    """
    manifest = {
        "name": name,
        "version": "1.0.0",
        "description": "A1 插件描述",
        "compat": {"engines": ["dsh"]},
        "adapters": [{
            "id": "http-api",
            "transport": "http",
            "url": "https://api.example.com/v1",
            "compat": {"engines": ["opencode", "codearts", "hermes",
                                   "codex", "dsh", "hwcloud"]},
        }],
        "commands": [
            {"name": "search", "adapters": ["http-api"]},
            {"name": "fetch", "adapters": ["http-api"]},
        ],
        "credentials": {
            "API_TOKEN": {"required": True, "inject": "header", "scope": "user"},
        },
        "bundled_skills": [{"name": "i5430-skill", "path": "skills/i5430-skill"}],
    }
    manifest.update(overrides)
    return manifest


def _b1_manifest(name: str = "i5430-b1-demo", version: str = "0.0.1", **overrides) -> dict:
    """B1 manifest.json（上传硬要求形态）。"""
    manifest = {
        "schema_version": "1.0",
        "name": name,
        "version": version,
        "display_name": f"{name} 插件",
        "description": "测试插件",
        "author": "tester",
        "category": "other",
    }
    manifest.update(overrides)
    return manifest


def _zip(files: dict, root: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"{root}/{rel}", content)
    return buf.getvalue()


def _upload(zip_bytes: bytes, name: str = "p.zip"):
    return client.post("/api/plugins/upload",
                       files={"file": (name, zip_bytes, "application/zip")},
                       data={"scope": "user"}, headers=_headers)


def _detail_manifest(plugin_id) -> dict:
    r = client.get(f"/api/plugins/by-id/{plugin_id}", headers=_headers)
    assert r.status_code == 200, r.text
    return json.loads(r.json()["manifest"])


class TestUploadA1OnlyDerivesB1:
    """A1-only 包：upload 200 且详情可见派生的 B1 manifest。"""

    def test_a1_only_upload_derives_b1(self, _fake_storage):
        a1 = _a1_plugin_json()
        zip_bytes = _zip({"plugin.json": json.dumps(a1, ensure_ascii=False)},
                         root="i5430-a1-demo")
        r = _upload(zip_bytes)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("manifest_derived") is True, body

        m = _detail_manifest(body["plugin_id"])
        assert m["schema_version"] == "1.0"
        # 直映字段（A1 schema 不含 display_name/author：展示名回落 name，作者空）
        assert m["name"] == a1["name"]
        assert m["version"] == a1["version"]
        assert m["display_name"] == a1["name"]
        assert m["description"] == a1["description"]
        assert m["author"] == ""
        # A1 无 category 字段 → B1 默认 other
        assert m["category"] == "other"
        # entry 由首个 http adapter 推导
        assert m["entry"]["kind"] == "rest"
        assert m["entry"]["base_url"] == "https://api.example.com/v1"
        # capabilities.tools 由 commands[].name 推导
        assert m["capabilities"]["tools"] == ["search", "fetch"]

        # Issue #5430 QA 复审判断项②：派生 B1 只是卡片投影，A1 原文随详情透出
        detail_body = client.get(f"/api/plugins/by-id/{body['plugin_id']}",
                                 headers=_headers).json()
        assert json.loads(detail_body["plugin_json"])["credentials"] == a1["credentials"]
        assert json.loads(detail_body["plugin_json"])["adapters"] == a1["adapters"]

    def test_derived_manifest_lands_in_package(self, _fake_storage):
        a1 = _a1_plugin_json(name="i5430-a1-pack")
        zip_bytes = _zip({"plugin.json": json.dumps(a1, ensure_ascii=False),
                          "README.md": "# demo"}, root="i5430-a1-pack")
        r = _upload(zip_bytes)
        assert r.status_code == 200, r.text
        # 存储的包内（{name}/ 前缀）含派生 manifest.json
        with db_lock:
            row = db.execute(
                "SELECT object_key, manifest FROM grape_t_plugin WHERE name='i5430-a1-pack'"
            ).fetchone()
        assert row is not None
        stored_zip = _fake_storage.objects[row[0]]
        with zipfile.ZipFile(io.BytesIO(stored_zip)) as zf:
            names = zf.namelist()
        assert "i5430-a1-pack/manifest.json" in names, names
        # 入库 manifest 与包内 manifest 同源（派生 B1）
        assert json.loads(row[1])["display_name"] == "i5430-a1-pack"

    @pytest.mark.parametrize("adapter,expected", [
        ({"id": "mcp-r", "transport": "mcp-remote", "url": "https://mcp.example.com/sse",
          "compat": {"engines": ["codex"]}},
         {"kind": "mcp_http", "url": "https://mcp.example.com/sse"}),
        ({"id": "mcp-s", "transport": "mcp-stdio", "command": "my-mcp",
          "compat": {"engines": ["codex"]}},
         {"kind": "mcp_stdio", "command": "my-mcp"}),
    ])
    def test_entry_derived_from_mcp_adapter(self, adapter, expected):
        name = f"i5430-{adapter['id']}"
        a1 = _a1_plugin_json(
            name=name, adapters=[adapter],
            commands=[{"name": "ping", "adapters": [adapter["id"]]}])
        r = _upload(_zip({"plugin.json": json.dumps(a1)}, root=name))
        assert r.status_code == 200, r.text
        m = _detail_manifest(r.json()["plugin_id"])
        assert m["entry"]["kind"] == expected["kind"]
        for k, v in expected.items():
            assert m["entry"][k] == v


class TestUploadThreeForms:
    """三形态组合：A1-only / A1+B1（显式 B1 优先）/ 仅 B1（行为不变）。"""

    def test_both_manifests_b1_wins(self):
        name = "i5430-both"
        a1 = _a1_plugin_json(name=name, version="1.0.0")
        b1 = _b1_manifest(name=name, version="2.0.0",
                          display_name="显式 B1", category="dev-tools",
                          entry={"kind": "rest", "base_url": "https://b1.example.com"},
                          capabilities={"tools": ["b1-only"]})
        zip_bytes = _zip({
            "plugin.json": json.dumps(a1, ensure_ascii=False),
            "manifest.json": json.dumps(b1, ensure_ascii=False),
        }, root=name)
        r = _upload(zip_bytes)
        assert r.status_code == 200, r.text
        assert r.json().get("manifest_derived") is False
        m = _detail_manifest(r.json()["plugin_id"])
        assert m["version"] == "2.0.0"
        assert m["display_name"] == "显式 B1"
        assert m["category"] == "dev-tools"
        assert m["capabilities"]["tools"] == ["b1-only"]

    def test_b1_only_upload_unchanged(self):
        name = "i5430-b1only"
        b1 = _b1_manifest(name=name, version="1.0.0")
        r = _upload(_zip({"manifest.json": json.dumps(b1)}, root=name))
        assert r.status_code == 200, r.text
        assert r.json().get("manifest_derived") is False
        m = _detail_manifest(r.json()["plugin_id"])
        assert m["name"] == name and m["version"] == "1.0.0"
        assert m["category"] == "other"

    def test_no_manifest_at_all_still_400(self):
        r = _upload(_zip({"README.md": "# x"}, root="i5430-empty"))
        assert r.status_code == 400
        assert r.json()["detail"].get("error_code") == "PLUGIN_MANIFEST_MISSING"


class TestInstallCredentialsDualForm:
    """install 兼容：credentials 注册表形态 / A1 列表形态 / A1 对象形态。"""

    def _install(self, name: str, credentials):
        body = {"name": name, "version": "1.0.0", "credentials": credentials}
        return client.post("/api/plugins/install", json=body, headers=_headers)

    def _installed(self, name: str) -> dict:
        r = client.get(f"/api/plugins/{name}", headers=_headers)
        assert r.status_code == 200, r.text
        return r.json()

    def test_registry_form_unchanged(self):
        name = "i5430-cred-registry"
        r = self._install(name, [{"key": "GITHUB_TOKEN", "label": "GitHub Token",
                                  "required": True}])
        assert r.status_code == 200, r.text
        assert self._installed(name)["credentials"] == [
            {"key": "GITHUB_TOKEN", "label": "GitHub Token", "required": True}]

    def test_a1_list_form_normalized(self):
        name = "i5430-cred-a1list"
        r = self._install(name, [{"name": "API_TOKEN", "type": "string",
                                  "inject": "header", "scope": "user",
                                  "expiry": "session", "required": True}])
        assert r.status_code == 200, r.text
        creds = self._installed(name)["credentials"]
        assert creds == [{"key": "API_TOKEN", "label": "API_TOKEN", "required": True}]

    def test_a1_object_form_normalized(self):
        name = "i5430-cred-a1obj"
        r = self._install(name, {"API_TOKEN": {"required": True, "inject": "env",
                                              "scope": "user", "expiry": "persistent"}})
        assert r.status_code == 200, r.text
        creds = self._installed(name)["credentials"]
        assert creds == [{"key": "API_TOKEN", "label": "API_TOKEN", "required": True}]


class TestInstallBundledSkillsDualForm:
    """install 兼容：bundled_skills A1 形态 {name,path} 与注册表形态。"""

    def _install(self, name: str, bundled_skills):
        body = {"name": name, "version": "1.0.0", "bundled_skills": bundled_skills}
        return client.post("/api/plugins/install", json=body, headers=_headers)

    def _installed(self, name: str) -> dict:
        r = client.get(f"/api/plugins/{name}", headers=_headers)
        assert r.status_code == 200, r.text
        return r.json()

    def test_registry_form_unchanged(self):
        name = "i5430-bs-registry"
        r = self._install(name, [{"skill_name": "i5430-bs-a", "display_name": "技能 A",
                                  "description": "d", "agent_type": "coding"}])
        assert r.status_code == 200, r.text
        assert self._installed(name)["bundled_skills"] == [
            {"skill_name": "i5430-bs-a", "display_name": "技能 A",
             "description": "d", "agent_type": "coding"}]

    def test_a1_form_normalized(self):
        name = "i5430-bs-a1"
        r = self._install(name, [{"name": "i5430-bs-b", "path": "skills/i5430-bs-b"}])
        assert r.status_code == 200, r.text
        bundled = self._installed(name)["bundled_skills"]
        assert bundled == [{"skill_name": "i5430-bs-b", "display_name": "i5430-bs-b",
                            "description": "", "agent_type": ""}]


class TestA1SchemaValidation:
    """Issue #5430 QA 复审判断项①：A1 先过 contracts/plugin.schema.json，非法 400。"""

    def test_missing_version_is_400_not_defaulted(self):
        a1 = _a1_plugin_json(name="i5430-inv-nover")
        a1.pop("version")
        r = _upload(_zip({"plugin.json": json.dumps(a1)}, root="i5430-inv-nover"))
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail.get("error_code") == "PLUGIN_JSON_INVALID"
        assert any("version" in e for e in detail.get("errors") or []), detail

    def test_schema_forbidden_extra_field_is_400(self):
        a1 = _a1_plugin_json(name="i5430-inv-extra")
        a1["display_name"] = "schema 禁止字段"
        r = _upload(_zip({"plugin.json": json.dumps(a1)}, root="i5430-inv-extra"))
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail.get("error_code") == "PLUGIN_JSON_INVALID"
        assert any("display_name" in e for e in detail.get("errors") or []), detail

    def test_malformed_plugin_json_is_400(self):
        r = _upload(_zip({"plugin.json": "{not-json"}, root="i5430-inv-json"))
        assert r.status_code == 400, r.text
        assert r.json()["detail"].get("error_code") == "PLUGIN_JSON_INVALID"

    def test_category_mapping_rule_unit(self):
        """A1 schema 无 category：映射规则以纯函数 seam 单测锁死。"""
        from src.domains.mgmt.plugin_market.compat import map_category
        assert map_category("product-integration") == "other"
        assert map_category("dev-tools") == "dev-tools"
        assert map_category("unknown-category") == "other"
        assert map_category(None) == "other"


class TestRepoScopeDerivedSourceGate:
    """Issue #5430 QA 复审阻断项：repo scope + source_ref 的 A1-only 包不得 409。

    派生包必须用包内原始 plugin.json 与 HEAD plugin.json 比对（A1 字段），
    不得拿派生 B1 投影（display_name/author/category/entry）比 HEAD A1。
    """

    REPO = "grape-dev/i5430-repo"
    SHA = "a" * 40

    def _repo_upload(self, zip_bytes: bytes, name: str):
        return client.post(
            "/api/plugins/upload",
            files={"file": (f"{name}.zip", zip_bytes, "application/zip")},
            data={"scope": "repo", "repo": self.REPO,
                  "source_repo": "grape-dev/plugin-src",
                  "source_ref": self.SHA},
            headers=_headers)

    def _patch_snapshot(self, monkeypatch, plugin_json: dict):
        import src.domains.mgmt.plugin_market.source_consistency as sc
        head_bytes = json.dumps(plugin_json, ensure_ascii=False, indent=2).encode()
        monkeypatch.setattr(sc, "fetch_source_repo_snapshot", lambda *a, **k: {
            "ok": True, "head_sha": self.SHA, "default_branch": "main",
            "files": {"plugin.json": head_bytes}})

    def test_repo_scope_a1_only_upload_passes(self, monkeypatch):
        name = "i5430-repo-a1"
        head = _a1_plugin_json(name=name)
        self._patch_snapshot(monkeypatch, head)
        # 包内 plugin.json 与 HEAD 语义相同、字节可不同（缩进/ensure_ascii）
        package_bytes = _zip({"plugin.json": json.dumps(
            _a1_plugin_json(name=name), ensure_ascii=True, separators=(",", ":"))},
            root=name)
        r = self._repo_upload(package_bytes, name)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["manifest_derived"] is True
        consistency = body["consistency"]
        assert consistency["status"] == "pass", consistency
        assert consistency["manifest_compared"] == "plugin.json"
        assert consistency["manifest_diff"] == []
        assert consistency["source_ref"] == self.SHA

    def test_repo_scope_derived_plugin_json_drift_still_409(self, monkeypatch):
        name = "i5430-repo-drift"
        self._patch_snapshot(monkeypatch, _a1_plugin_json(name=name))
        tampered = _a1_plugin_json(name=name, version="1.0.1")
        r = self._repo_upload(
            _zip({"plugin.json": json.dumps(tampered)}, root=name), name)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail.get("error_code") == "PLUGIN_SOURCE_MISMATCH"
        diff = detail["consistency"]["manifest_diff"]
        assert [d["field"] for d in diff] == ["version"], diff