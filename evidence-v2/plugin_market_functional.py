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

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
from src.kernel.id_gen import uuid7_str

init_database()
client = TestClient(app)

OUT = []


def rec(name, ok, detail=""):
    OUT.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail) if detail else ""))


from src.domains.mgmt.auth.grape_account_db import create_grape_account
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.domains.mgmt.auth.grape_account_db import get_token_version

RK = "gitcode:qa/plug-repo"
UID = {}


def seed_member():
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

import src.domains.runtime.storage as storage_mod
from src.domains.runtime.storage import StorageBackend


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

import src.domains.mgmt.routes.plugins as plugins_routes

async def _fake_consistency(*a, **kw):
    return {"ok": True, "checked": False, "stub": "qa"}

plugins_routes._check_source_consistency = _fake_consistency


def a1_json(name):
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
    mf = a1_json(name)
    return mf


def zip_bytes(name, version="1.0.0", extra=None):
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


r = client.get("/api/plugins?scope=official")
rec("A0 匿名列表 401", r.status_code == 401, r.status_code)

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

r = client.post("/api/plugin-market/validate-package",
                files={"file": ("plugin.zip", b"not a zip", "application/zip")},
                headers=H_MEMBER)
bad_zip = r.status_code == 400
rec("A3 坏 zip 400 结构化错误", bad_zip, _show(r))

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
structured = r.status_code == 200 and j.get("valid") is False and isinstance(j.get("errors"), list) and j["errors"]
rec("A4 缺 commands → L0 valid=false + 结构化 errors", structured,
    (j.get("errors") or [{}])[0].get("code") if structured else _show(r))

r = client.get(f"/api/plugins?scope=repo&repo={RK}&sort=latest&page=1&page_size=20", headers=H_MEMBER)
lst_ok = r.status_code == 200 and any(p.get("name") == NAME for p in r.json().get("plugins", []))
rec("A5 列表命中新上架插件", lst_ok, _show(r) if not lst_ok else f"total={r.json().get('total')}")

r = client.get("/api/plugins/categories", headers=H_MEMBER)
rec("A6 categories 200", r.status_code == 200 and "categories" in r.json(), r.status_code)

r = client.get(f"/api/plugins/search?q={NAME}", headers=H_MEMBER)
sr = r.json()
hit = r.status_code == 200 and any(p.get("name") == NAME for p in sr.get("plugins", []))
mr = next((p.get("match_reason") for p in sr.get("plugins", []) if p.get("name") == NAME), "")
rec("A7 搜索命中 + match_reason", hit, mr)

r = client.get(f"/api/plugins/by-id/{PID}", headers=H_MEMBER)
d = r.json()
det_ok = r.status_code == 200 and d.get("name") == NAME and d.get("manifest")
rec("A8 by-id 详情含 manifest", det_ok, f"zip_url={'zip_url' in d}, scope={d.get('scope')}")

r = client.get(f"/api/plugins/by-id/{PID}", headers=H_OTHER)
rec("A9 非 repo 成员读详情 403", r.status_code == 403, r.status_code)

r = client.post(f"/api/plugins/{PID}/like", json={}, headers=H_MEMBER)
rec("A10 点赞 200 liked", r.status_code == 200 and r.json().get("liked") is True, _show(r))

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


install_body = json.loads(json.dumps(MF))
install_body["scope"] = "user"
r = client.post("/api/plugins/install", json=install_body, headers=H_MEMBER)
rec("B1 scope=user 安装（official 页签实际提交）", r.status_code == 200, _show(r))

r = client.get("/api/plugins/installed", headers=H_MEMBER)
inst = {p.get("name"): p for p in r.json().get("plugins", [])}
b1 = NAME in inst and inst[NAME].get("scope") == "user"
rec("B2 装后 installed 列表 scope=user（个人档）", b1,
    inst.get(NAME, {}).get("scope") if NAME in inst else "missing")

install_body["scope"] = "repo"
install_body["repo"] = RK
r = client.post("/api/plugins/install", json=install_body, headers=H_MEMBER)
rec("B3 scope=repo member 安装 200", r.status_code == 200, _show(r))

r = client.post("/api/plugins/install", json=install_body, headers=H_OTHER)
rec("B4 scope=repo 非成员 403", r.status_code == 403, r.status_code)


r = client.post(f"/api/plugins/{NAME}/credentials",
                json={"config": {"MY_TOKEN": "secret-1", "FREE_KEY": "nope"}}, headers=H_MEMBER)
j = r.json()
rec("C1 声明凭据保存 200", r.status_code == 200, _show(r))
rec("C2 未声明键被丢弃（configured_keys 只含声明键）",
    j.get("configured_keys") == ["MY_TOKEN"], j.get("configured_keys"))

r = client.get(f"/api/plugins/{NAME}/credentials", headers=H_MEMBER)
j = r.json()
rec("C3 GET credentials 回显 configured_keys", j.get("configured_keys") == ["MY_TOKEN"],
    _show(r))
rec("C4 complete=true（required 声明键齐）", j.get("complete") is True, j.get("complete"))

r = client.put("/api/settings/credentials",
              json={"provider": f"plugin:{NAME}", "config": {"FREE_KEY": "value-1"}},
              headers=H_MEMBER)
put_status = r.status_code
rec("C5 自由行 PUT /settings/credentials 状态码（如实）", True, f"{put_status} {r.text[:120]}")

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

r = client.get(f"/api/plugins/{NAME}/credentials", headers=H_MEMBER)
rec("C7 自由行键不进插件凭据回显", "FREE_KEY" not in (r.json().get("configured_keys") or []),
    r.json().get("configured_keys"))

r = client.get(f"/api/plugins/{NAME}/config", headers=H_MEMBER)
rec("C8 GET config 空对象起步", r.status_code == 200 and r.json().get("config") == {}, _show(r))
r = client.put(f"/api/plugins/{NAME}/config",
               json={"config": {"run.text": "hello"}}, headers=H_MEMBER)
rec("C9 PUT config 保存差异项", r.status_code == 200, _show(r))
r = client.get(f"/api/plugins/{NAME}/config", headers=H_MEMBER)
rec("C10 回读 run.text=hello", r.json().get("config", {}).get("run.text") == "hello", _show(r))


r = client.post("/api/plugin-market/convert",
                json={"source_type": "openapi_url", "source": "http://example.com/openapi.json",
                      "overrides": {}}, headers=H_MEMBER)
d1_ok = r.status_code == 400 and (r.json().get("detail", {}).get("errors") or r.json().get("errors"))
rec("D1 http:// 源被 https 门禁拒（结构化 errors）", d1_ok,
    (d1_ok and (r.json()["detail"]["errors"][0].get("code"))) or r.text[:140])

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
import src.domains.mgmt.plugin_market.source_fetch as sf
client_fetch = sf.fetch_text


def stub_fetch(url, **kw):
    return SPEC


sf.fetch_text = stub_fetch
import src.domains.mgmt.routes.plugin_market as pmr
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

r = client.post("/api/plugin-market/convert",
                json={"source_type": "openapi_url",
                      "source": "https://example.com/openapi.json",
                      "overrides": {"name": f"{TAG}-wizard", "commands": ["listpets"]}},
                headers=H_MEMBER)
j = r.json()
kept = [c.get("name") for c in (j.get("commands") or [])]
rec("D5 命令裁剪只留 listpets", kept == ["listpets"], kept)

b64 = j.get("package", {}).get("base64")
r = client.post("/api/plugin-market/validate-package",
                files={"file": ("wz.zip", base64.b64decode(b64), "application/zip")},
                headers=H_MEMBER)
rec("D6 生成包过 L0 门禁", r.status_code == 200 and r.json().get("valid") is True, _show(r)[:200])


r = client.post("/api/plugins/install-requests",
                json={"repo_key": RK, "plugin_name": f"{TAG}-missing", "reason": "qa check"},
                headers=H_MEMBER)
rec("E1 队列创建 200/4xx（如实）", True, f"{r.status_code} {_show(r)}")
r = client.get(f"/api/plugins/install-requests?repo_key={RK}", headers=H_MEMBER)
q_ok = r.status_code == 200
rec("E2 队列列表 member 可读", q_ok, _show(r)[:150])
r = client.get(f"/api/plugins/install-requests?repo_key={RK}", headers=H_OTHER)
rec("E3 队列列表非成员 403", r.status_code == 403, r.status_code)

r = client.get(f"/api/plugins/{NAME}/skills", headers=H_MEMBER)
rec("F1 捆绑技能端点 200", r.status_code == 200, _show(r)[:120])

r = client.delete(f"/api/plugins/{NAME}?scope=user", headers=H_MEMBER)
rec("F2 卸载 user 档 200", r.status_code == 200, _show(r))
r = client.get("/api/plugins/installed", headers=H_MEMBER)
rec("F3 卸载后 installed 无此插件", NAME not in [p.get("name") for p in r.json().get("plugins", [])])

cleanup()

n_fail = sum(1 for _, ok, _ in OUT if not ok)
print(f"\n== {len(OUT)} checks, {n_fail} FAIL ==")
