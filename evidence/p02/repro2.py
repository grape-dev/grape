#!/usr/bin/env python3
"""Issue #5430 证据链②（C1/B1 回归）：存量口径行为不变。

运行：`python3 evidence/p02/repro2.py`（退出码 0 = 全绿）

断言（修复前后都应通过 = 零回退）：
1. 仅含 B1 `manifest.json` 的包上传 200，`manifest_derived=false`；
2. A1+B1 双清单包上传 200，**显式 B1 优先**（version/category/display_name/capabilities 取自 B1）；
3. 注册表/C1 形态 install（`{key,label,required}` / `{skill_name,...}`）200，读回原样；
4. 两种清单均缺 → 仍 400 `PLUGIN_MANIFEST_MISSING`（不因兼容层放宽）。
"""
import json
import sys

from _harness import Evidence, cleanup, detail, make_client, upload, zip_package

B1_MANIFEST = {
    "schema_version": "1.0",
    "name": "ev5430-b1-only",
    "version": "0.0.1",
    "display_name": "纯 B1 插件",
    "description": "C1 回归样本",
    "author": "tester",
    "category": "dev-tools",
}

A1_SIDE = {
    "name": "ev5430-both",
    "version": "1.0.0",
    "description": "A1 侧描述",
    "compat": {"engines": ["dsh"]},
    "adapters": [{"id": "http-api", "transport": "http",
                  "url": "https://a1.example.com",
                  "compat": {"engines": ["opencode", "codearts", "hermes",
                                         "codex", "dsh", "hwcloud"]}}],
    "commands": [{"name": "a1_cmd", "adapters": ["http-api"]}],
}

B1_SIDE = {
    "schema_version": "1.0",
    "name": "ev5430-both",
    "version": "2.0.0",
    "display_name": "显式 B1 优先",
    "description": "B1 侧描述",
    "author": "tester",
    "category": "other",
    "entry": {"kind": "rest", "base_url": "https://b1.example.com"},
    "capabilities": {"tools": ["b1_cmd"]},
}


def main() -> int:
    ev = Evidence("Issue #5430 证据②：B1/C1 存量口径回归不破")
    client, headers, _fake, ctx = make_client()
    try:
        # 1) 仅 B1
        r1 = upload(client, headers, "ev5430-b1-only", zip_package("ev5430-b1-only", {
            "manifest.json": json.dumps(B1_MANIFEST, ensure_ascii=False)}))
        ev.check("仅 B1 上传 200", r1.status_code == 200,
                 f"status={r1.status_code} {r1.text[:200]}")
        b1 = r1.json()
        ev.check("仅 B1 响应 manifest_derived=false", b1.get("manifest_derived") is False,
                 f"manifest_derived={b1.get('manifest_derived')!r}")
        m1 = json.loads(detail(client, headers, b1.get("plugin_id")).json().get("manifest") or "{}")
        ev.check("仅 B1 详情 version/category 不变",
                 m1.get("version") == "0.0.1" and m1.get("category") == "dev-tools",
                 f"{m1.get('version')} / {m1.get('category')}")
        ev.check("仅 B1 详情无 entry（不凭空派生）", "entry" not in m1, f"entry={m1.get('entry')!r}")

        # 2) A1 + B1 双清单 → B1 优先
        r2 = upload(client, headers, "ev5430-both", zip_package("ev5430-both", {
            "plugin.json": json.dumps(A1_SIDE, ensure_ascii=False),
            "manifest.json": json.dumps(B1_SIDE, ensure_ascii=False)}))
        ev.check("双清单上传 200", r2.status_code == 200,
                 f"status={r2.status_code} {r2.text[:200]}")
        b2 = r2.json()
        ev.check("双清单响应 manifest_derived=false", b2.get("manifest_derived") is False,
                 f"manifest_derived={b2.get('manifest_derived')!r}")
        m2 = json.loads(detail(client, headers, b2.get("plugin_id")).json().get("manifest") or "{}")
        ev.check("双清单以显式 B1 为准（version/display_name/category）",
                 m2.get("version") == "2.0.0"
                 and m2.get("display_name") == "显式 B1 优先"
                 and m2.get("category") == "other",
                 f"{m2.get('version')} / {m2.get('display_name')} / {m2.get('category')}")
        ev.check("双清单 entry/capabilities 取自 B1",
                 m2.get("entry", {}).get("base_url") == "https://b1.example.com"
                 and m2.get("capabilities", {}).get("tools") == ["b1_cmd"],
                 f"entry={m2.get('entry')!r} tools={m2.get('capabilities', {}).get('tools')!r}")

        # 3) C1/注册表形态 install 原样
        body = {
            "name": "ev5430-c1-install",
            "version": "1.0.0",
            "credentials": [{"key": "GITHUB_TOKEN", "label": "GitHub Token", "required": True}],
            "bundled_skills": [{"skill_name": "ev5430-bs-a", "display_name": "技能 A",
                                "description": "d", "agent_type": "coding"}],
        }
        r3 = client.post("/api/plugins/install", json=body, headers=headers)
        ev.check("C1 形态 install 200", r3.status_code == 200,
                 f"status={r3.status_code} {r3.text[:200]}")
        d3 = client.get("/api/plugins/ev5430-c1-install", headers=headers).json()
        ev.check("C1 credentials 原样",
                 d3.get("credentials") == [
                     {"key": "GITHUB_TOKEN", "label": "GitHub Token", "required": True}],
                 f"credentials={d3.get('credentials')!r}")
        ev.check("C1 bundled_skills 原样",
                 d3.get("bundled_skills") == [
                     {"skill_name": "ev5430-bs-a", "display_name": "技能 A",
                      "description": "d", "agent_type": "coding"}],
                 f"bundled_skills={d3.get('bundled_skills')!r}")

        # 4) 两种清单均缺 → 仍 400
        r4 = upload(client, headers, "ev5430-none", zip_package("ev5430-none", {
            "README.md": "# none"}))
        code = (r4.json().get("detail") or {}).get("error_code") if r4.status_code == 400 else ""
        ev.check("两清单均缺仍 400 PLUGIN_MANIFEST_MISSING",
                 r4.status_code == 400 and code == "PLUGIN_MANIFEST_MISSING",
                 f"status={r4.status_code} error_code={code!r}")
    finally:
        cleanup(ctx)
    return ev.finish()


if __name__ == "__main__":
    sys.exit(main())