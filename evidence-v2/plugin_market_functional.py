# -*- coding: utf-8 -*-
"""PR #2871 插件市场功能验证（evidence-v3）——按「前端页面实际发出的请求形状」打后端。

不测样式：逐个功能点走真实 API（TestClient + 本地 sqlite + 存储/网络打桩），
验证页面背后的功能链路与数据正确性。四类重点：
  A. 页面主链路：列表/分类/搜索/详情/点赞/版本族/回滚/上传/删除
  B. 安装 scope 契约：official 页签下前端实际会提交 scope=user（下拉只剩 repo）——
     后端接受吗？装到哪？
  C. 凭据链路：manifest 声明键保存/回显；自由行 PUT /settings/credentials
     {provider,config}（UpdateCredentials 无此字段——验证是否静默丢弃/403）
  D. 向导：convert 三源（openapi 打桩）/https 门禁/命令裁剪；上传链 L0
纪律：不粉饰，实际发生什么写什么。
"""
import base64
import io
import json
import os
import sys
import uuid
import zipfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.kernel.id_gen import uuid7_str  # noqa: E402

init_database()
client = TestClient(app)

OUT = []


def rec(name, ok, detail=""):
    OUT.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail) if detail else ""))


# ── 账号：member / outsider ────────────────────────────────────────────────
from src.domains.mgmt.auth.grape_account_db import create_grape_account
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.domains.mgmt.auth.grape_account_db import get_token_version

RK = "gitcode:qa/plug-repo"
UID = {}


def seed_member():
    """member 托管 RK（user_repos+managed_repos 双写，对齐 tests _seed_member 口径）。"""
    full = RK.split(":", 1)[1]
    owner, repo_name = full.split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (str(MEMBER_ID), RK))
        c.execute("INSERT INTO user_repos (user_id, repo_key) VALUES (?,?)", (str(MEMBER_ID), RK))
        if not c.execute("SELECT 1 FROM managed_repos WHERE repo_key=?", (RK,)).fetchone():
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                      (RK, owner, repo_name, full))
        db.commit()


def mkuser(tag):
    uname = f"qa_plug_{tag}_{uuid.uuid4().hex[:6]}"
    acc = create_grape_account(uname, "", "test123")
    UID[tag] = acc
    return {"Authorization": f"Bearer {create_access_token(acc['id'], acc['username'], get_token_version(acc['id']))}"}


H_MEMBER = mkuser("member")
H_OTHER = mkuser("outsider")
MEMBER_ID = UID["member"]["id"]

# member 托管 RK 仓库（repo 档写入的前提）——在 cleanup() 之后种

TAG = "qa" + uuid.uuid4().hex[:5]


def cleanup():
    with db_lock:
        c = db.cursor()
        for sql in (
            f"DELETE FROM grape_t_plugin WHERE name LIKE '{TAG}-%'",
            f"DELETE FROM grape_t_plugin_registry WHERE name LIKE '{TAG}-%'",
            f"DELETE FROM grape_t_plugin_config_overlays WHERE plugin_id LIKE '{TAG}-%'",
            "DELETE FROM managed_repos WHERE repo_key=?",
        ):
            try:
                c.execute(sql, (MEMBER_ID,) if "managed_repos" in sql else ())
            except Exception:
                pass
        try:
            c.execute("DELETE FROM user_credentials WHERE provider LIKE ?", (f"plugin:{TAG}-%",))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (str(MEMBER_ID), RK))
        except Exception:
            pass
        db.commit()


cleanup()
seed_member()

# ── 存储打桩（上传链不触 OBS）───────────────────────────────────────────────
import src.domains.runtime.storage as storage_mod  # noqa: E402
from src.domains.runtime.storage import StorageBackend  # noqa: E402


class FakeStorage(StorageBackend):
    def __init__(self):
        self.objects = {}
        self.default_expires = 300

    def backend_name(self):
        return "obs"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def presign_get(self, key, expires=300, **kw):
        return f"https://fake-obs/{key}?sig=x&expires={expires}"

    def load_bytes(self, key):
        return self.objects.get(key, b"")

    def read_bytes(self, key):
        return self.objects.get(key, b"")

    def read_file(self, key, path):
        with open(path, "wb") as f:
            f.write(self.objects.get(key, b""))

    def save_stream(self, key, stream, **kw):
        self.objects[key] = stream.read() if hasattr(stream, "read") else b""
        return key

    def exists(self, key):
        return key in self.objects

    def list_keys(self, prefix="", **kw):
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_object(self, key):
        self.objects.pop(key, None)

    def delete_prefix(self, prefix):
        for k in list(self.objects):
            if k.startswith(prefix):
                del self.objects[k]

    def temporary_url(self, key, expires=300, **kw):
        return f"https://fake-obs/{key}?temp=x&expires={expires}"


storage_mod.get_storage = (lambda _f=FakeStorage(): lambda: _f)()

# repo 档上传的来源一致性门控打桩（网络面：VCS HEAD 比对不触真远端；
# 门控契约本身由 test_issue_1798 系列覆盖，本脚本聚焦 API 链路）
import src.domains.mgmt.routes.plugins as plugins_routes  # noqa: E402

async def _fake_consistency(*a, **kw):
    return {"ok": True, "checked": False, "stub": "qa"}

plugins_routes._check_source_consistency = _fake_consistency


def a1_json(name):
    # A1 plugin.json（contracts/plugin.schema.json）：credentials 为映射形态
    # {KEY: {label, required, inject}}（键名 ^[A-Z][A-Z0-9_]*$）
    return {
        "name": f"{TAG}-{name}",
        "version": "1.0.0",
        "description": f"functional check {name}",
        "adapters": [{
            "id": "default",
            "transport": "cli",
            "command": "demo-weather",
            "compat": {"engines": ["opencode", "codearts", "hermes", "codex", "dsh", "hwcloud"]},
        }],
        "commands": [{
            "name": "run",
            "adapters": ["default"],
            "params": [{"name": "text", "type": "string", "required": True,
                        "description": "input text"}],
        }],
        "permissions": {"exec": ["demo-weather"]},
        "credentials": {"MY_TOKEN": {"required": True, "inject": "env"}},
    }


def b1_json(name, version="1.0.0"):
    # B1 manifest.json：schema_version='1.0' + category 六 slug 之一
    return {
        "schema_version": "1.0",
        "name": f"{TAG}-{name}",
        "version": version,
        "display_name": f"QA {name}",
        "description": f"functional check {name}",
        "author": "qa",
        "category": "dev-tools",
    }


def manifest_factory(name):
    # install 端点用的 A1 形状（install 校验 A1；credentials 声明随包带）
    mf = a1_json(name)
    return mf


def zip_bytes(name, version="1.0.0", extra=None):
    """根目录 plugin.json(A1) + manifest.json(B1) + bin/run.sh（双清单口径）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.json", json.dumps(a1_json(name)))
        zf.writestr("manifest.json", json.dumps(b1_json(name, version)))
        zf.writestr("bin/run.sh", "#!/bin/sh\necho ok\n")
        for k, v in (extra or {}).items():
            zf.writestr(k, v)
    return buf.getvalue()


def _show(r):
    try:
        return json.dumps(r.json(), ensure_ascii=False)[:240]
    except Exception:
        return r.text[:200]


MF = manifest_factory("alpha")
NAME = MF["name"]

# ═══ A. 页面主链路 ═════════════════════════════════════════════════════════

# A0 匿名 401
r = client.get("/api/plugins?scope=official")
rec("A0 匿名列表 401", r.status_code == 401, r.status_code)

# A1 L0 门禁 + 上传（repo 档，member）
r = client.post("/api/plugin-market/validate-package",
                files={"file": ("plugin.zip", zip_bytes("alpha"), "application/zip")},
                headers=H_MEMBER)
l0_ok = r.status_code == 200 and r.json().get("valid") is True
rec("A1 validate-package 合法包 valid=true", l0_ok, _show(r) if not l0_ok else "valid")

r = client.post("/api/plugins/upload",
                files={"file": ("plugin.zip", zip_bytes("alpha"), "application/zip")},
                data={"scope": "repo", "repo": RK, "category_id": "0",
                      "source_repo": RK.split(":", 1)[1],
                      "source_ref": "a" * 40},
                headers=H_MEMBER)
up_ok = r.status_code == 200
rec("A2 上传上架（repo 档）200", up_ok, _show(r))
PID = r.json().get("plugin_id") or r.json().get("id") if up_ok else None

# A2b 坏 zip → 结构化错误（页面的 pm__l0err 面板）
r = client.post("/api/plugin-market/validate-package",
                files={"file": ("plugin.zip", b"not a zip", "application/zip")},
                headers=H_MEMBER)
bad_zip = r.status_code == 400
rec("A3 坏 zip 400 结构化错误", bad_zip, _show(r))

# A3 缺 commands：仅 A1 plugin.json（触发派生路径）缺 commands → L0 结构化错误
BAD_A1 = a1_json("bad")
BAD_A1.pop("commands")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zf:
    zf.writestr("plugin.json", json.dumps(BAD_A1))
    zf.writestr("bin/run.sh", "#!/bin/sh\necho ok\n")
r = client.post("/api/plugin-market/validate-package",
                files={"file": ("plugin.zip", buf.getvalue(), "application/zip")},
                headers=H_MEMBER)
j = r.json()
# 前端契约：schema 不合法 → 200 + valid=false + errors 清单（pm__l0err 面板消费）
structured = r.status_code == 200 and j.get("valid") is False and isinstance(j.get("errors"), list) and j["errors"]
rec("A4 缺 commands → L0 valid=false + 结构化 errors", structured,
    (j.get("errors") or [{}])[0].get("code") if structured else _show(r))

# A4 列表（repo scope 按当前仓库）——页面 loadPlugins 的形状
r = client.get(f"/api/plugins?scope=repo&repo={RK}&sort=latest&page=1&page_size=20", headers=H_MEMBER)
lst_ok = r.status_code == 200 and any(p.get("name") == NAME for p in r.json().get("plugins", []))
rec("A5 列表命中新上架插件", lst_ok, _show(r) if not lst_ok else f"total={r.json().get('total')}")

# A5 分类
r = client.get("/api/plugins/categories", headers=H_MEMBER)
rec("A6 categories 200", r.status_code == 200 and "categories" in r.json(), r.status_code)

# A6 搜索（match_reason 行内命中）
r = client.get(f"/api/plugins/search?q={NAME}", headers=H_MEMBER)
sr = r.json()
hit = r.status_code == 200 and any(p.get("name") == NAME for p in sr.get("plugins", []))
mr = next((p.get("match_reason") for p in sr.get("plugins", []) if p.get("name") == NAME), "")
rec("A7 搜索命中 + match_reason", hit, mr)

# A7 详情（by-id）
r = client.get(f"/api/plugins/by-id/{PID}", headers=H_MEMBER)
d = r.json()
det_ok = r.status_code == 200 and d.get("name") == NAME and d.get("manifest")
rec("A8 by-id 详情含 manifest", det_ok, f"zip_url={'zip_url' in d}, scope={d.get('scope')}")

# A8 outsider 读 repo 插件详情 403（页面的 detail_forbidden 文案路径）
r = client.get(f"/api/plugins/by-id/{PID}", headers=H_OTHER)
rec("A9 非 repo 成员读详情 403", r.status_code == 403, r.status_code)

# A9 点赞
r = client.post(f"/api/plugins/{PID}/like", json={}, headers=H_MEMBER)
rec("A10 点赞 200 liked", r.status_code == 200 and r.json().get("liked") is True, _show(r))

# A10 版本族 + 上传新版 + 回滚
r = client.post("/api/plugins/upload",
                files={"file": ("plugin.zip", zip_bytes("alpha", "2.0.0"), "application/zip")},
                data={"scope": "repo", "repo": RK, "category_id": "0",
                      "source_repo": RK.split(":", 1)[1],
                      "source_ref": "b" * 40},
                headers=H_MEMBER)
rec("A11 上传 2.0.0（版本族）", r.status_code == 200, _show(r))
r = client.get(f"/api/plugins/by-id/{PID}/versions", headers=H_MEMBER)
vs = r.json().get("versions", [])
two = r.status_code == 200 and len([v for v in vs if v.get("version") == "2.0.0"]) == 1
eff2 = any(v.get("effective") and v.get("version") == "2.0.0" for v in vs)
rec("A12 版本族两行且 2.0.0 生效", two and eff2, f"versions={[v.get('version') for v in vs]}")

r = client.post(f"/api/plugins/by-id/{PID}/rollback", json={"version": "1.0.0"}, headers=H_MEMBER)
rec("A13 回滚到 1.0.0", r.status_code == 200, _show(r))
r = client.get(f"/api/plugins/by-id/{PID}", headers=H_MEMBER)
rec("A14 回滚后详情 version=1.0.0", r.json().get("version") == "1.0.0", r.json().get("version"))

# ═══ B. 安装 scope 契约（official 页签前端行为）════════════════════════════

# B1 official 页签下页面的实际提交：scope=user（下拉被裁成只剩 repo 后遗留）
install_body = json.loads(json.dumps(MF))
install_body["scope"] = "user"
r = client.post("/api/plugins/install", json=install_body, headers=H_MEMBER)
rec("B1 scope=user 安装（official 页签实际提交）", r.status_code == 200, _show(r))

r = client.get("/api/plugins/installed", headers=H_MEMBER)
inst = {p.get("name"): p for p in r.json().get("plugins", [])}
b1 = NAME in inst and inst[NAME].get("scope") == "user"
rec("B2 装后 installed 列表 scope=user（个人档）", b1,
    inst.get(NAME, {}).get("scope") if NAME in inst else "missing")

# B2 repo 安装：member 正常
install_body["scope"] = "repo"
install_body["repo"] = RK
r = client.post("/api/plugins/install", json=install_body, headers=H_MEMBER)
rec("B3 scope=repo member 安装 200", r.status_code == 200, _show(r))

# B3 repo 安装：outsider 403
r = client.post("/api/plugins/install", json=install_body, headers=H_OTHER)
rec("B4 scope=repo 非成员 403", r.status_code == 403, r.status_code)

# ═══ C. 凭据链路 ═══════════════════════════════════════════════════════════

# C1 声明键 + 夹带未声明键 → 后端只收声明键（页面自由行走这条端点会被静默丢弃）
r = client.post(f"/api/plugins/{NAME}/credentials",
                json={"config": {"MY_TOKEN": "secret-1", "FREE_KEY": "nope"}}, headers=H_MEMBER)
j = r.json()
rec("C1 声明凭据保存 200", r.status_code == 200, _show(r))
rec("C2 未声明键被丢弃（configured_keys 只含声明键）",
    j.get("configured_keys") == ["MY_TOKEN"], j.get("configured_keys"))

# C2 回显存在性
r = client.get(f"/api/plugins/{NAME}/credentials", headers=H_MEMBER)
j = r.json()
rec("C3 GET credentials 回显 configured_keys", j.get("configured_keys") == ["MY_TOKEN"],
    _show(r))
rec("C4 complete=true（required 声明键齐）", j.get("complete") is True, j.get("complete"))

# C3 页面自由行真实路径：PUT /settings/credentials {provider, config}
r = client.put("/api/settings/credentials",
              json={"provider": f"plugin:{NAME}", "config": {"FREE_KEY": "value-1"}},
              headers=H_MEMBER)
put_status = r.status_code
rec("C5 自由行 PUT /settings/credentials 状态码（如实）", True, f"{put_status} {r.text[:120]}")

# C4 数据面真相：user_credentials 里有没有 plugin:{NAME} 行、字段是否落库
row = None
with db_lock:
    try:
        row = db.execute(
            "SELECT provider, kind, config_json FROM user_credentials WHERE user_id=? AND provider LIKE ?",
            (MEMBER_ID, f"plugin:{TAG}%")).fetchall()
    except Exception as e:
        row = f"ERR {e}"
plugin_rows = [r for r in row if str(r[0]) == f"plugin:{NAME}"] if isinstance(row, list) else []
rec("C6 user_credentials 是否落 plugin:{NAME} 行", bool(plugin_rows),
    (str(plugin_rows[0])[:160] if plugin_rows else
     f"无该 provider 行（{len(row) if isinstance(row, list) else 0} 行匹配 plugin:{TAG}%）"))

# C5 再验：自由行键不会出现在插件凭据回显里（前端 savedFreeRows 因此只靠会话内存）
r = client.get(f"/api/plugins/{NAME}/credentials", headers=H_MEMBER)
rec("C7 自由行键不进插件凭据回显", "FREE_KEY" not in (r.json().get("configured_keys") or []),
    r.json().get("configured_keys"))

# C6 运行参数（A4 个人档）
r = client.get(f"/api/plugins/{NAME}/config", headers=H_MEMBER)
rec("C8 GET config 空对象起步", r.status_code == 200 and r.json().get("config") == {}, _show(r))
r = client.put(f"/api/plugins/{NAME}/config",
               json={"config": {"run.text": "hello"}}, headers=H_MEMBER)
rec("C9 PUT config 保存差异项", r.status_code == 200, _show(r))
r = client.get(f"/api/plugins/{NAME}/config", headers=H_MEMBER)
rec("C10 回读 run.text=hello", r.json().get("config", {}).get("run.text") == "hello", _show(r))

# ═══ D. 向导（#5518）════════════════════════════════════════════════════════

# D0 https 门禁：http:// 源 → 结构化 400
r = client.post("/api/plugin-market/convert",
                json={"source_type": "openapi_url", "source": "http://example.com/openapi.json",
                      "overrides": {}}, headers=H_MEMBER)
d1_ok = r.status_code == 400 and (r.json().get("detail", {}).get("errors") or r.json().get("errors"))
rec("D1 http:// 源被 https 门禁拒（结构化 errors）", d1_ok,
    (d1_ok and (r.json()["detail"]["errors"][0].get("code"))) or r.text[:140])

# D1 openapi 生成（打桩 fetch_text；带 servers/https，对齐测试口径）
SPEC = json.dumps({
    "openapi": "3.0.3",
    "info": {"title": "Petstore", "version": "1.0", "description": "pets",
             "contact": {"url": "https://petstore.example.com"}},
    "servers": [{"url": "https://api.petstore.example.com/v1"}],
    "components": {"securitySchemes": {"apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}},
    "paths": {
        "/pets": {"get": {"operationId": "listPets", "summary": "list pets", "tags": ["pets"]},
                  "post": {"operationId": "createPet", "summary": "create pet", "tags": ["pets"]}},
    },
})
import src.domains.mgmt.plugin_market.source_fetch as sf  # noqa: E402
client_fetch = sf.fetch_text


def stub_fetch(url, **kw):
    return SPEC


sf.fetch_text = stub_fetch
import src.domains.mgmt.routes.plugin_market as pmr  # noqa: E402
pmr._fetch_source_text = stub_fetch

r = client.post("/api/plugin-market/convert",
                json={"source_type": "openapi_url",
                      "source": "https://example.com/openapi.json",
                      "overrides": {"name": f"{TAG}-wizard", "display_name": "WizardQA",
                                    "category": "dev-tools", "description": "wz"}},
                headers=H_MEMBER)
j = r.json()
ok_cvt = r.status_code == 200 and j.get("plugin_json", {}).get("name") == f"{TAG}-wizard"
cmds = [c.get("name") for c in (j.get("commands") or [])]
rec("D2 openapi→插件生成（commands 派生）", ok_cvt and len(cmds) >= 2, f"commands={cmds}")
rec("D3 生成物含 package.base64（页面上架用）",
    bool(j.get("package", {}).get("base64")), j.get("package", {}).get("filename"))
rec("D4 l0 静态自检 valid", (j.get("l0") or {}).get("valid") is True, _show(r)[:150])

# D2 命令裁剪 overrides.commands（生成名被规范化为小写：listPets→listpets）
r = client.post("/api/plugin-market/convert",
                json={"source_type": "openapi_url",
                      "source": "https://example.com/openapi.json",
                      "overrides": {"name": f"{TAG}-wizard", "commands": ["listpets"]}},
                headers=H_MEMBER)
j = r.json()
kept = [c.get("name") for c in (j.get("commands") or [])]
rec("D5 命令裁剪只留 listpets", kept == ["listpets"], kept)

# D3 向导产物直接走上传链（前端 submitWizard 的 base64→zip 路径）
b64 = j.get("package", {}).get("base64")
r = client.post("/api/plugin-market/validate-package",
                files={"file": ("wz.zip", base64.b64decode(b64), "application/zip")},
                headers=H_MEMBER)
rec("D6 生成包过 L0 门禁", r.status_code == 200 and r.json().get("valid") is True, _show(r)[:200])

# ═══ E. 安装队列（#5490）═══════════════════════════════════════════════════

r = client.post("/api/plugins/install-requests",
                json={"repo_key": RK, "plugin_name": f"{TAG}-missing", "reason": "qa check"},
                headers=H_MEMBER)
rec("E1 队列创建 200/4xx（如实）", True, f"{r.status_code} {_show(r)}")
r = client.get(f"/api/plugins/install-requests?repo_key={RK}", headers=H_MEMBER)
q_ok = r.status_code == 200
rec("E2 队列列表 member 可读", q_ok, _show(r)[:150])
r = client.get(f"/api/plugins/install-requests?repo_key={RK}", headers=H_OTHER)
rec("E3 队列列表非成员 403", r.status_code == 403, r.status_code)

# ═══ F. 捆绑技能 / 卸载 ════════════════════════════════════════════════════
r = client.get(f"/api/plugins/{NAME}/skills", headers=H_MEMBER)
rec("F1 捆绑技能端点 200", r.status_code == 200, _show(r)[:120])

r = client.delete(f"/api/plugins/{NAME}?scope=user", headers=H_MEMBER)
rec("F2 卸载 user 档 200", r.status_code == 200, _show(r))
r = client.get("/api/plugins/installed", headers=H_MEMBER)
rec("F3 卸载后 installed 无此插件", NAME not in [p.get("name") for p in r.json().get("plugins", [])])

# 收尾
cleanup()

n_fail = sum(1 for _, ok, _ in OUT if not ok)
print(f"\n== {len(OUT)} checks, {n_fail} FAIL ==")
