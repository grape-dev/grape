#!/usr/bin/env python3
"""Issue #5430 证据链①（A1 主链）：A1-only 上传派生 B1 + A1 形态 install 可装。

运行：`python3 evidence/p02/repro.py`（退出码 0 = 全绿）

修复前（dev 基线）事实：
- zip 仅含 A1 `plugin.json` → `POST /api/plugins/upload` 400
  `PLUGIN_MANIFEST_MISSING`（plugins.py 插件根只认 manifest.json）；
- A1 形态 `credentials={name,...}` / `bundled_skills={name,path}` →
  `POST /api/plugins/install` 400「credentials 条目缺少 key」。

修复后（本 PR）逐条断言：
1. A1-only 上传 200 且响应 `manifest_derived=true`；
2. 市场详情 `manifest` 即派生 B1（直映字段 / category 六枚举 / entry / capabilities.tools）；
3. 存储包内含派生 `manifest.json`（随包存储，安装侧读同一份）；
4. A1 形态 install 200，读取归一化为注册表口径（credentials.key / skill_name）。
"""
import json
import sys

from _harness import (
    Evidence, cleanup, detail, make_client, upload, zip_package)

A1_PLUGIN_JSON = {
    "name": "ev5430-a1-demo",
    "version": "1.0.0",
    "description": "A1 creator 产出示例",
    # A1 schema（contracts/plugin.schema.json）additionalProperties=false：
    # display_name/author/category 不是合法字段，creator 不应产出（QA 复审判断项③）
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
    "bundled_skills": [{"name": "ev5430-skill", "path": "skills/ev5430-skill"}],
}


def main() -> int:
    ev = Evidence("Issue #5430 证据①：A1-only 上传派生 B1 + A1 形态 install")
    client, headers, fake, ctx = make_client()
    try:
        # 1) A1-only 上传
        zip_bytes = zip_package("ev5430-a1-demo", {
            "plugin.json": json.dumps(A1_PLUGIN_JSON, ensure_ascii=False),
            "README.md": "# a1 demo",
        })
        r = upload(client, headers, "ev5430-a1-demo", zip_bytes)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        ev.check("A1-only 上传返回 200", r.status_code == 200, f"status={r.status_code} {r.text[:200]}")
        ev.check("响应标记 manifest_derived=true", body.get("manifest_derived") is True,
                 f"manifest_derived={body.get('manifest_derived')!r}")

        plugin_id = body.get("plugin_id")
        if not plugin_id:
            return ev.finish()

        # 2) 市场详情 manifest = 派生 B1
        d = detail(client, headers, plugin_id)
        ev.check("市场详情 200", d.status_code == 200, f"status={d.status_code}")
        manifest = json.loads(d.json().get("manifest") or "{}")
        ev.check("派生 B1 schema_version=1.0", manifest.get("schema_version") == "1.0",
                 f"schema_version={manifest.get('schema_version')!r}")
        ev.check("name/version 直映",
                 manifest.get("name") == A1_PLUGIN_JSON["name"]
                 and manifest.get("version") == A1_PLUGIN_JSON["version"],
                 f"{manifest.get('name')}@{manifest.get('version')}")
        ev.check("display_name 回落 name / author 空（A1 无这两字段）",
                 manifest.get("display_name") == A1_PLUGIN_JSON["name"]
                 and manifest.get("author") == "",
                 f"{manifest.get('display_name')} / {manifest.get('author')!r}")
        from src.domains.mgmt.plugin_market.compat import map_category
        ev.check("category 映射六枚举 slug（product-integration→other）",
                 map_category("product-integration") == "other"
                 and manifest.get("category") == "other",
                 f"category={manifest.get('category')!r}")
        ev.check("entry 由首个 http adapter 推导（rest + base_url）",
                 manifest.get("entry", {}).get("kind") == "rest"
                 and manifest.get("entry", {}).get("base_url") == "https://api.example.com/v1",
                 f"entry={manifest.get('entry')!r}")
        ev.check("capabilities.tools 由 commands[].name 推导",
                 manifest.get("capabilities", {}).get("tools") == ["search", "fetch"],
                 f"tools={manifest.get('capabilities', {}).get('tools')!r}")
        # Issue #5430 QA 复审判断项②：派生 B1 只是卡片投影，详情透出 A1 原文
        pj = d.json().get("plugin_json") or ""
        try:
            pj_obj = json.loads(pj)
        except Exception:
            pj_obj = {}
        ev.check("市场详情透出 A1 plugin.json（credentials/adapters 完整）",
                 pj_obj.get("credentials") == A1_PLUGIN_JSON["credentials"]
                 and pj_obj.get("adapters") == A1_PLUGIN_JSON["adapters"],
                 f"plugin_json.credentials={pj_obj.get('credentials')!r}")

        # 3) 存储包内含派生 manifest.json
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.execute(
                "SELECT object_key FROM grape_t_plugin WHERE name='ev5430-a1-demo'").fetchone()
        import io
        import zipfile
        stored = fake.objects.get(row[0]) if row else None
        names = []
        if stored:
            with zipfile.ZipFile(io.BytesIO(stored)) as zf:
                names = zf.namelist()
        ev.check("存储包内含派生 manifest.json",
                 "ev5430-a1-demo/manifest.json" in names, f"namelist={names}")

        # 4) A1 形态 install
        install_body = {
            "name": "ev5430-a1-install",
            "version": "1.0.0",
            "credentials": [{"name": "API_TOKEN", "type": "string", "inject": "header",
                             "scope": "user", "expiry": "session", "required": True}],
            "bundled_skills": [{"name": "ev5430-skill", "path": "skills/ev5430-skill"}],
        }
        ri = client.post("/api/plugins/install", json=install_body, headers=headers)
        ev.check("A1 形态 install 返回 200", ri.status_code == 200,
                 f"status={ri.status_code} {ri.text[:200]}")
        rd = client.get("/api/plugins/ev5430-a1-install", headers=headers)
        installed = rd.json() if rd.status_code == 200 else {}
        ev.check("credentials 归一化为注册表口径 {key,label,required}",
                 installed.get("credentials") == [
                     {"key": "API_TOKEN", "label": "API_TOKEN", "required": True}],
                 f"credentials={installed.get('credentials')!r}")
        ev.check("bundled_skills 归一化为注册表口径 {skill_name,...}",
                 installed.get("bundled_skills") == [
                     {"skill_name": "ev5430-skill", "display_name": "ev5430-skill",
                      "description": "", "agent_type": ""}],
                 f"bundled_skills={installed.get('bundled_skills')!r}")
    finally:
        cleanup(ctx)
    return ev.finish()


if __name__ == "__main__":
    sys.exit(main())