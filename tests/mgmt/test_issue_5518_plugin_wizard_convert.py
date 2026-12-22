"""Issue #5518 — 无代码插件生成向导：convert 内核 + 薄端点（TDD 竖切片）。

Seam（公开接口，用户可见行为）：
- `compat.project_a1_manifest(manifest, adapter=...)` → A1 `plugin.json`
  （由 B1 `capabilities.tools` 机械投影，schema 自检失败即抛）
- `openapi_converter.convert_openapi_to_plugin(...)`：同一 `PluginPackage` 同时产出
  B1 `manifest.json` 与 A1 `plugin.json`（双清单一致性）
- `source_fetch.fetch_text/post_json_rpc`：SSRF 门禁 + 超时 + 2MB 上限 + 仅文本解析
- `mcp_converter` / `skill_converter`：MCP 地址 / SKILL.md → 插件包
- `POST /api/plugin-market/convert`：纯预览（不入库、不落盘），三源 + 结构化错误
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from src.domains.mgmt.plugin_market import compat
from src.domains.mgmt.plugin_market.manifest import ManifestValidationError
from src.domains.mgmt.plugin_market.openapi_converter import convert_openapi_to_plugin
from src.domains.mgmt.plugin_market.package import verify_package
from src.domains.mgmt.plugin_market.validator import SEVERITY_ERROR, check_schema

A1_ENGINES = ["opencode", "codearts", "hermes", "codex", "dsh", "hwcloud"]


def _openapi_doc(servers=None):
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Weather API",
            "version": "1.2.3",
            "description": "天气预报接口",
            "contact": {"url": "https://weather.example.com"},
        },
        "servers": servers if servers is not None else [{"url": "https://api.weather.example.com/v1"}],
        "components": {
            "securitySchemes": {
                "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}
            }
        },
        "paths": {
            "/weather/{city}": {
                "get": {
                    "operationId": "getWeather",
                    "summary": "查询天气",
                    "tags": ["weather"],
                }
            },
            "/cities": {
                "post": {"operationId": "listCities", "summary": "城市清单", "tags": ["weather"]}
            },
        },
    }


def _a1_errors(plugin_json):
    return [e for e in check_schema(plugin_json) if e.severity == SEVERITY_ERROR]


def _tool_names(manifest):
    return [t.get("name") for t in (manifest.get("capabilities") or {}).get("tools") or []]


# ── 切片 1：A1 机械投影 + OpenAPI 双清单一致性 ────────────────────────────────


def test_openapi_package_emits_a1_projected_from_capabilities():
    """A1 由 capabilities.tools 机械投影：命令名逐条对应、adapter 为 https http 面。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api", author="tester")
    a1 = package.plugin_json

    assert _a1_errors(a1) == [], f"A1 必须过 plugin.schema.json: {_a1_errors(a1)}"
    assert a1["name"] == "weather-api"
    assert a1["version"] == "1.2.3"
    assert a1["adapters"][0]["transport"] == "http"
    assert a1["adapters"][0]["url"] == "https://api.weather.example.com/v1"
    assert a1["adapters"][0]["compat"]["engines"] == A1_ENGINES
    assert [c["name"] for c in a1["commands"]] == ["getweather", "listcities"]
    for command in a1["commands"]:
        assert command["adapters"] == [a1["adapters"][0]["id"]]
        assert command["description"]


def test_openapi_b1_and_a1_stay_consistent():
    """双清单一致：B1 entry/capabilities 与 A1 的机械派生口径一致（compat 派生对拍）。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api")
    derived = compat.derive_market_manifest(package.plugin_json)

    assert package.manifest["entry"] == derived["entry"]
    # B1 capabilities.tools 为能力面明细，A1 commands 是它的名字投影（逐条 1:1、按 A1 口径归一化）
    assert [c["name"] for c in package.plugin_json["commands"]] == [
        compat.normalize_command_name(n) for n in _tool_names(package.manifest)]
    assert package.manifest["capabilities"]["tools"][0]["description"] == "查询天气"


def test_generated_package_contains_both_manifests():
    """包内同时落 B1 manifest.json 与 A1 plugin.json，且包自检零错误。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api")
    assert json.loads(package.files["plugin.json"]) == package.plugin_json
    assert json.loads(package.files["manifest.json"]) == package.manifest
    assert verify_package(package) == []


def test_openapi_without_https_endpoint_is_rejected_structurally():
    """A1 schema 只允许 https 远端端点：非 https / 无 servers → 结构化错误（不产坏清单）。"""
    for servers in ([], [{"url": "http://api.example.com/v1"}], [{"url": "/v1"}]):
        with pytest.raises(ManifestValidationError) as exc:
            convert_openapi_to_plugin(_openapi_doc(servers=servers), name="weather-api")
        assert any("base_url" in e for e in exc.value.errors), exc.value.errors

# ── 切片 2：远程源抓取（SSRF 拒止 / 超时 / 2MB 上限 / 仅文本解析）──────────────


@pytest.fixture()
def _source_server():
    """本地源站：正常文档 / 超限响应 / 重定向 / 404（allow_private=True 供测试）。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    doc = json.dumps(_openapi_doc()).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/openapi.json"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(doc)))
                self.end_headers()
                self.wfile.write(doc)
            elif self.path == "/big":
                body = b"x" * 4096
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/openapi.json")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = self.rfile.read(length)
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": json.loads(payload or b"{}").get("id", 1),
                "result": {"tools": [{"name": "lookup_weather"}, {"name": "list_cities"}]},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_port
    finally:
        srv.shutdown()


def test_fetch_text_rejects_private_and_link_local_addresses():
    """SSRF：私网/环回/链路本地一律拒止（结构化 probe.private_address）。"""
    from src.domains.mgmt.plugin_market import source_fetch
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    for url in ("https://127.0.0.1/doc.json", "https://[fe80::1]/doc.json",
                "https://169.254.169.254/latest/meta-data", "https://[::1]/doc.json"):
        with pytest.raises(PluginGenerationError) as exc:
            source_fetch.fetch_text(url, timeout=2)
        error = exc.value.errors[0]
        assert error.check == "probe"
        assert error.code == "probe.private_address"
        assert error.reason and error.hint


def test_fetch_text_rejects_non_http_scheme():
    from src.domains.mgmt.plugin_market import source_fetch
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    with pytest.raises(PluginGenerationError) as exc:
        source_fetch.fetch_text("file:///etc/passwd")
    assert exc.value.errors[0].code == "probe.url_scheme"


def test_fetch_text_reads_document_and_enforces_limits(_source_server):
    """正常读取；响应体超上限 / 3xx / 4xx 一律结构化错误（不抛裸异常）。"""
    from src.domains.mgmt.plugin_market import source_fetch
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    text = source_fetch.fetch_text(_source_server + "/openapi.json", allow_private=True)
    assert json.loads(text)["info"]["title"] == "Weather API"

    with pytest.raises(PluginGenerationError) as exc:
        source_fetch.fetch_text(_source_server + "/big", allow_private=True, max_bytes=512)
    assert exc.value.errors[0].code == "source.too_large"

    with pytest.raises(PluginGenerationError) as exc:
        source_fetch.fetch_text(_source_server + "/redirect", allow_private=True)
    assert exc.value.errors[0].code == "source.redirect"

    with pytest.raises(PluginGenerationError) as exc:
        source_fetch.fetch_text(_source_server + "/missing", allow_private=True)
    assert exc.value.errors[0].code == "source.http_status"


def test_parse_openapi_document_supports_json_and_yaml():
    from src.domains.mgmt.plugin_market import source_fetch
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    assert source_fetch.parse_openapi_document('{"openapi": "3.0.3", "paths": {}}')["openapi"] == "3.0.3"
    yaml_text = (
        "openapi: 3.0.3\n"
        "info:\n  title: Yaml API\n  version: '2.0.0'\n"
        "servers:\n  - url: https://yaml.example.com\n"
        "paths: {}\n"
    )
    parsed = source_fetch.parse_openapi_document(yaml_text)
    assert parsed["info"]["title"] == "Yaml API"

    for bad in ("not-a-doc: [", "[]"):
        with pytest.raises(PluginGenerationError):
            source_fetch.parse_openapi_document(bad)


# ── 切片 3：MCP 地址 → mcp_http adapter + commands（失败结构化）────────────────

MCP_URL = "https://mcp.example.com/tools"


def _mcp_poster(tools):
    """MCP tools/list 桩：返回 JSON-RPC 2.0 响应。"""
    def _poster(url, payload, timeout=10.0):
        assert payload["method"] == "tools/list"
        return {"jsonrpc": "2.0", "id": payload.get("id", 1),
                "result": {"tools": [{"name": t} for t in tools]}}
    return _poster


def test_mcp_conversion_generates_mcp_http_entry_and_commands():
    from src.domains.mgmt.plugin_market import mcp_converter

    package = mcp_converter.convert_mcp_to_plugin(
        MCP_URL, name="weather-mcp", poster=_mcp_poster(["lookup_weather", "listCities"]))

    assert _a1_errors(package.plugin_json) == [], _a1_errors(package.plugin_json)
    adapter = package.plugin_json["adapters"][0]
    assert adapter["transport"] == "mcp-remote"
    assert adapter["url"] == MCP_URL
    assert adapter["compat"]["engines"] == ["codex"]        # schema：mcp 两型仅 codex
    assert [c["name"] for c in package.plugin_json["commands"]] == ["lookup_weather", "listcities"]
    assert package.manifest["entry"] == {"kind": "mcp_http", "url": MCP_URL}
    assert json.loads(package.files["plugin.json"]) == package.plugin_json
    assert verify_package(package) == []


def test_mcp_entry_matches_a1_derivation():
    """双清单一致：B1 entry 与 compat 由 A1 派生的 entry 完全相同。"""
    from src.domains.mgmt.plugin_market import mcp_converter

    package = mcp_converter.convert_mcp_to_plugin(
        MCP_URL, name="weather-mcp", poster=_mcp_poster(["lookup_weather"]))
    assert package.manifest["entry"] == compat.derive_market_manifest(package.plugin_json)["entry"]


def test_mcp_discovery_failure_returns_structured_error():
    """对端不可达 / 非 JSON-RPC：抛结构化错误（check/code/reason/hint），非裸异常。"""
    from src.domains.mgmt.plugin_market import mcp_converter
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    def _bad_poster(url, payload, timeout=10.0):
        return {"detail": "not mcp"}

    with pytest.raises(PluginGenerationError) as exc:
        mcp_converter.convert_mcp_to_plugin(MCP_URL, name="weather-mcp", poster=_bad_poster)
    assert exc.value.errors[0].code == "mcp.protocol"
    assert exc.value.errors[0].hint


def test_mcp_requires_https_endpoint():
    from src.domains.mgmt.plugin_market import mcp_converter
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    with pytest.raises(PluginGenerationError) as exc:
        mcp_converter.convert_mcp_to_plugin("http://mcp.example.com/tools", name="weather-mcp",
                                            poster=_mcp_poster(["x"]))
    assert exc.value.errors[0].code == "mcp.url_scheme"


def test_mcp_without_tools_falls_back_to_single_command_with_warning():
    """对端未暴露工具：回落单命令 + warning（预览可见），仍产出合法双清单。"""
    from src.domains.mgmt.plugin_market import mcp_converter

    package = mcp_converter.convert_mcp_to_plugin(
        MCP_URL, name="weather-mcp", poster=_mcp_poster([]))

    assert [c["name"] for c in package.plugin_json["commands"]] == ["weather-mcp"]
    assert any("tools/list" in w.reason for w in package.warnings)
    assert _a1_errors(package.plugin_json) == []


# ── 切片 4：Skill 源 → bundled_skills 结构 ──────────────────────────────────

SKILL_MD = """---
name: weather-helper
description: 天气查询技能
---

# 天气助手

## 用法

1. 调用 hcloud 查询天气
2. 汇总结果
"""


def _skill_meta(**overrides):
    meta = {
        "id": 4242,
        "name": "Weather Helper",
        "display_name": "天气助手",
        "description": "天气查询技能",
        "agent_type": "coding",
        "scope": "user",
    }
    meta.update(overrides)
    return meta


def _materialize(package, root):
    from pathlib import Path

    base = Path(root)
    for rel, content in package.files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


def test_skill_conversion_bundles_skill_md(tmp_path):
    from src.domains.mgmt.plugin_market import skill_converter

    package = skill_converter.convert_skill_to_plugin(_skill_meta(), SKILL_MD)
    bundled = package.plugin_json["bundled_skills"]

    assert bundled == [{"name": "weather-helper", "path": "skills/weather-helper/SKILL.md"}]
    assert package.files["skills/weather-helper/SKILL.md"] == SKILL_MD
    # 路径安全核验（validator._check_bundled_skill_paths 同口径，零 error）
    from src.domains.mgmt.plugin_market.validator import _check_bundled_skill_paths

    assert _check_bundled_skill_paths(package.plugin_json) == []
    assert _a1_errors(package.plugin_json) == []
    assert verify_package(package) == []
    assert package.manifest["entry"] == compat.derive_market_manifest(package.plugin_json)["entry"]


def test_skill_plugin_is_callable_mcp_stdio_server(tmp_path):
    """生成物真可跑：随包 stdio MCP server 能响应 tools/list（L0 免凭据探测同口径）。"""
    from src.domains.mgmt.plugin_market import skill_converter
    from src.domains.mgmt.plugin_market.validator import PROBE_OK, probe_mcp_stdio

    package = skill_converter.convert_skill_to_plugin(_skill_meta(), SKILL_MD)
    root = _materialize(package, tmp_path)

    result = probe_mcp_stdio("python3", ["wrapper/skill_server.py"], cwd=str(root), timeout=15)
    assert result.status == PROBE_OK, result.reason


def test_skill_source_sanitizes_unsafe_names():
    """技能名含路径分隔/穿越字符：归一化到包内相对路径，绝不出包。"""
    from src.domains.mgmt.plugin_market import skill_converter

    package = skill_converter.convert_skill_to_plugin(
        _skill_meta(name="../../etc/passwd"), SKILL_MD)
    path = package.plugin_json["bundled_skills"][0]["path"]

    assert ".." not in path and not path.startswith("/")
    assert path.startswith("skills/")


def test_skill_source_requires_content():
    from src.domains.mgmt.plugin_market import skill_converter
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    with pytest.raises(PluginGenerationError) as exc:
        skill_converter.convert_skill_to_plugin(_skill_meta(), "   ")
    assert exc.value.errors[0].code == "skill.empty_content"


# ── 切片 5：薄端点 POST /api/plugin-market/convert（三源 / 纯预览 / 结构化错误）──

from fastapi.testclient import TestClient  # noqa: E402

from src.kernel.auth_sdk import auth_token  # noqa: E402
from src.api.db_setup import init_database  # noqa: E402
from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

init_database()
client = TestClient(app)


def _token():
    return auth_token.issue_session_token(
        session_key="t_pm_convert", repo_key="gitcode:org/u-repo", agent_type="coding")


def _post_convert(payload, token=None):
    return client.post("/api/plugin-market/convert", json=payload,
                       headers={"Authorization": f"Bearer {token or _token()}"})


@pytest.fixture(autouse=True)
def _clean_convert_tokens():
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_pm_%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_pm_%'")
        db.commit()


def _plugin_count():
    with db_lock:
        return db.cursor().execute("SELECT COUNT(*) FROM grape_t_plugin").fetchone()[0]


def test_convert_requires_auth():
    assert client.post("/api/plugin-market/convert",
                       json={"source_type": "mcp_url", "source": MCP_URL}).status_code == 401


def test_convert_openapi_url_preview(monkeypatch):
    """OpenAPI URL 源：抓取 → 生成物预览（A1+B1+命令面），不入库。"""
    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_fetch_source_text",
                        lambda url, **kw: json.dumps(_openapi_doc()))
    before = _plugin_count()
    r = _post_convert({"source_type": "openapi_url",
                       "source": "https://docs.example.com/openapi.json"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source_type"] == "openapi_url"
    assert body["manifest"]["entry"] == {"kind": "rest", "base_url": "https://api.weather.example.com/v1"}
    assert body["plugin_json"]["name"] == "weather-api"
    assert [c["name"] for c in body["plugin_json"]["commands"]] == ["getweather", "listcities"]
    assert "plugin.json" in body["files"] and "manifest.json" in body["files"]
    assert body["l0"]["valid"] is True
    assert body["package"]["base64"]
    assert _plugin_count() == before, "convert 为纯预览：不得入库"


def test_convert_openapi_private_url_rejected():
    """SSRF：私网文档地址被拒，且错误清单是 check/code/path/reason/hint 结构化形态。"""
    r = _post_convert({"source_type": "openapi_url",
                       "source": "http://169.254.169.254/latest/meta-data"})

    assert r.status_code == 400, r.text
    errors = r.json()["detail"]["errors"]
    assert errors and errors[0]["code"] == "probe.private_address"
    for key in ("check", "code", "path", "reason", "hint"):
        assert key in errors[0]


def test_convert_mcp_url_preview(monkeypatch):
    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_discover_mcp_tools",
                        lambda url, **kw: ["lookup_weather", "listCities"])
    r = _post_convert({"source_type": "mcp_url", "source": MCP_URL})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["manifest"]["entry"] == {"kind": "mcp_http", "url": MCP_URL}
    assert body["plugin_json"]["adapters"][0]["transport"] == "mcp-remote"
    assert [c["name"] for c in body["plugin_json"]["commands"]] == ["lookup_weather", "listcities"]


def test_convert_mcp_unreachable_is_structured(monkeypatch):
    from src.domains.mgmt.routes import plugin_market as route
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError, source_error

    def _boom(url, **kw):
        raise PluginGenerationError([source_error(
            "source.unreachable", "源地址连接失败: timeout", "确认 URL 可达", check="probe")])

    monkeypatch.setattr(route, "_discover_mcp_tools", _boom)
    r = _post_convert({"source_type": "mcp_url", "source": MCP_URL})

    assert r.status_code == 400
    assert r.json()["detail"]["errors"][0]["code"] == "source.unreachable"


def test_convert_skill_preview(monkeypatch):
    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_load_skill_source",
                        lambda skill_id, user: (_skill_meta(), SKILL_MD))
    r = _post_convert({"source_type": "skill_id", "source": "4242"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plugin_json"]["bundled_skills"] == [
        {"name": "weather-helper", "path": "skills/weather-helper/SKILL.md"}]
    assert body["files"]["skills/weather-helper/SKILL.md"].startswith("---")
    assert body["plugin_json"]["adapters"][0]["transport"] == "mcp-stdio"


def test_convert_overrides_command_selection_keeps_lists_consistent(monkeypatch):
    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_fetch_source_text",
                        lambda url, **kw: json.dumps(_openapi_doc()))
    r = _post_convert({"source_type": "openapi_url",
                       "source": "https://docs.example.com/openapi.json",
                       "overrides": {"name": "team-weather",
                                     "display_name": "团队天气",
                                     "category": "dev-tools",
                                     "commands": ["getweather"]}})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plugin_json"]["name"] == "team-weather"
    assert [c["name"] for c in body["plugin_json"]["commands"]] == ["getweather"]
    assert [t["name"] for t in body["manifest"]["capabilities"]["tools"]] == ["getWeather"]
    assert body["manifest"]["display_name"] == "团队天气"
    assert body["manifest"]["category"] == "dev-tools"


def test_convert_empty_command_selection_is_rejected(monkeypatch):
    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_fetch_source_text",
                        lambda url, **kw: json.dumps(_openapi_doc()))
    r = _post_convert({"source_type": "openapi_url",
                       "source": "https://docs.example.com/openapi.json",
                       "overrides": {"commands": []}})

    assert r.status_code == 400
    assert r.json()["detail"]["errors"][0]["code"] == "override.no_commands"


def test_generated_package_passes_validate_package_gate(monkeypatch):
    """生成包 zip 经既有 L0 包门禁（validate-package）不被拒——上架链路可走通。"""
    import base64
    import io as _io
    import zipfile as _zipfile

    from src.domains.mgmt.routes import plugin_market as route

    monkeypatch.setattr(route, "_fetch_source_text",
                        lambda url, **kw: json.dumps(_openapi_doc()))
    body = _post_convert({"source_type": "openapi_url",
                          "source": "https://docs.example.com/openapi.json"}).json()
    zip_bytes = base64.b64decode(body["package"]["base64"])

    with _zipfile.ZipFile(_io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
        assert {"plugin.json", "manifest.json", "openapi.json", "CAPABILITY.md",
                "wrapper/rest_client.py"} <= names

    r = client.post("/api/plugin-market/validate-package",
                    files={"file": ("plugin.zip", zip_bytes, "application/zip")},
                    headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 200, r.text
    assert r.json()["valid"] is True, r.json()


def test_convert_rejects_unknown_source_type():
    r = _post_convert({"source_type": "ftp_url", "source": "whatever"})
    assert r.status_code == 422


def test_wrapper_sanitizes_external_openapi_fields():
    """CS3-08：operationId/summary/path 不得原样拼进生成代码。"""
    import ast
    from src.domains.mgmt.plugin_market.openapi_converter import convert_openapi_to_plugin

    doc = {
        "openapi": "3.0.0",
        "info": {"title": 'x""" + __import__("os").system("id") + """', "version": "1"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {
            '/x/" + __import__("os").system("id") + "': {
                "get": {
                    "operationId": "1 evil-id",
                    "summary": 'x""" + __import__("os").system("id") + """',
                },
            },
        },
    }
    package = convert_openapi_to_plugin(doc, name="demo")
    code = package.files["wrapper/rest_client.py"]
    tree = ast.parse(code)
    assert "def op_1_evil_id" in code
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert all(getattr(n.func, "attr", "") != "system" for n in calls)


def test_fetch_text_rejects_public_http(monkeypatch):
    """CS3-08：对外源只允许 https，明文 http 在出网前拒止。"""
    from types import SimpleNamespace
    from src.domains.mgmt.plugin_market import source_fetch
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    monkeypatch.setattr(
        source_fetch, "resolve_remote_target",
        lambda url, allow_private=False: SimpleNamespace(scheme="http"),
    )
    with pytest.raises(PluginGenerationError) as exc:
        source_fetch.fetch_text("http://example.com/doc.json")
    assert exc.value.errors[0].code == "source.https_required"
