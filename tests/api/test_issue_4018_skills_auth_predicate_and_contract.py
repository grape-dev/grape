import io
import os
import sys
import uuid
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.storage import StorageBackend

client = TestClient(app)

_REPO = "gitcode:dev4018/repo-a"
_REPO_FULL = "dev4018/repo-a"
_SKILL = "issue4018-predicate"


class FakeStorage(StorageBackend):
    def __init__(self):
        self.objects = {}
        self.default_expires = 300

    def backend_name(self):
        return "obs"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def save_stream(self, key, source):
        with open(source, "rb") as f:
            self.objects[key] = f.read()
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

    def exists(self, key):
        return key in self.objects

    def list_keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_object(self, key):
        return self.objects.pop(key, None) is not None

    def delete_prefix(self, prefix):
        keys = [k for k in self.objects if k.startswith(prefix)]
        for k in keys:
            self.objects.pop(k, None)
        return len(keys)

    def temporary_url(self, key, expires=300):
        return f"https://obs.test/{key}"

    def copy_object(self, src, dst):
        if src in self.objects:
            self.objects[dst] = self.objects[src]
            return True
        return False


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from src.api.db_setup import init_database
    init_database()
    fake = FakeStorage()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    from src.domains.runtime.storage import reset_storage
    reset_storage()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue4018%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's4018_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't4018_%'")
        db.commit()
        c.execute("INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name) "
                  "VALUES (?, 'dev4018', 'repo-a')", (_REPO,))
        db.commit()
    yield fake
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue4018%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's4018_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't4018_%'")
        db.commit()


def _zip_bytes(name: str = _SKILL) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{name}/SKILL.md",
                    f"---\nname: {name}\nversion: 1.0.0\ndescription: 4018 predicate test\n---\n\n## 场景\n测试")
        zf.writestr(f"{name}/references/design.md", "# Design\n参考")
        zf.writestr(f"{name}/references/sub-a/SKILL.md",
                    "---\nname: sub-a\ndescription: 4018 sub skill\n---\n\n## 子技能\n内容")
    return buf.getvalue()


def _tk_headers(repo_key: str = _REPO) -> dict:
    tok = auth_token.issue_session_token(
        session_key=f"s4018_{uuid.uuid4().hex[:8]}", repo_key=repo_key, agent_type="coding")
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers():
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    uname = f"t4018_{uuid.uuid4().hex[:6]}"
    uid = create_grape_account(uname, "", "test123")
    return {"Authorization": "Bearer " + create_access_token(uid["id"], uid["username"],
                                                             get_token_version(uid["id"]))}, uid["id"]


def _upload_repo_skill(headers, name: str = _SKILL) -> int:
    r = client.post("/api/skills/upload",
                    files={"file": (f"{name}.zip", _zip_bytes(name))},
                    data={"agent_type": "coding", "scope": "repo", "repo": _REPO,
                          "summary": "4018 测试摘要"},
                    headers=headers)
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo'",
                         (name,)).fetchone()
    assert row, "repo 技能记录缺失"
    return row[0]


def _skill_id(name: str = _SKILL) -> int:
    with db_lock:
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo'",
                         (name,)).fetchone()
    return row[0] if row else None


class TestIssue4018PredicateUnity:

    def test_list_item_carries_readable_true_for_bound_repo_session(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        r = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=_tk_headers())
        assert r.status_code == 200, r.text
        items = [s for s in r.json()["skills"] if s["id"] == sid]
        assert items, f"list 未返回目标技能 {sid}"
        item = items[0]
        assert "readable" in item, f"list 项缺 readable 标注: {sorted(item)}"
        assert item["readable"] is True
        assert item.get("access") == "repo", item

    def test_list_item_carries_readable_false_for_unauthorized_third_party(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        headers, _ = _jwt_headers()
        r = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=headers)
        assert r.status_code == 200, r.text
        items = [s for s in r.json()["skills"] if s["id"] == sid]
        assert items, "第三方按既有可见性仍可见（本单不收紧 list）"
        item = items[0]
        assert item["readable"] is False
        assert item.get("access") == "none", item

    def test_by_id_family_status_matches_list_readable_flag(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        third, _ = _jwt_headers()
        lr = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=third)
        flagged = {s["id"]: s["readable"] for s in lr.json()["skills"]}
        assert flagged.get(sid) is False
        for sub in ("", "/versions", "/files", "/related"):
            r = client.get(f"/api/skills/by-id/{sid}{sub}", headers=third)
            assert r.status_code == 403, f"readable=False 但 by-id{sub or ''} 非 403: {r.status_code}"
        lr2 = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=_tk_headers())
        flagged2 = {s["id"]: s["readable"] for s in lr2.json()["skills"]}
        assert flagged2.get(sid) is True
        for sub in ("", "/versions", "/files", "/related"):
            r = client.get(f"/api/skills/by-id/{sid}{sub}", headers=_tk_headers())
            assert r.status_code == 200, f"readable=True 但 by-id{sub or ''} 非 200: {r.status_code} {r.text[:200]}"

    def test_official_skill_access_flag(self):
        with db_lock:
            row = db.execute("SELECT id FROM skill WHERE scope='official' LIMIT 1").fetchone()
        if not row:
            pytest.skip("测试库无 official 技能")
        r = client.get("/api/skills?scope=official", headers=_tk_headers())
        assert r.status_code == 200
        items = {s["id"]: s for s in r.json()["skills"]}
        item = items.get(row[0])
        if item is None:
            pytest.skip("official 样例不在当前过滤页")
        assert item["readable"] is True
        assert item.get("access") == "official", item
        d = client.get(f"/api/skills/by-id/{row[0]}", headers=_tk_headers())
        assert d.status_code == 200

    def test_list_item_does_not_expose_internal_owner_id(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        r = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=_tk_headers())
        assert r.status_code == 200, r.text
        item = next((s for s in r.json()["skills"] if s["id"] == sid), None)
        assert item is not None
        assert "owner_id" not in item, f"list 项暴露内部字段 owner_id: {sorted(item)}"

    def test_sub_list_unauthorized_third_party_403(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        third, _ = _jwt_headers()
        r = client.get(f"/api/skills/{sid}/sub", headers=third)
        assert r.status_code == 403, f"sub list 未按 detail 同谓词拒绝第三方: {r.status_code}"
        assert "上传者" in r.json()["detail"]["message"]

    def test_sub_list_authorized_caller_200(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        r = client.get(f"/api/skills/{sid}/sub", headers=_tk_headers())
        assert r.status_code == 200, r.text

    def test_sub_list_official_skill_200(self):
        with db_lock:
            row = db.execute("SELECT id FROM skill WHERE scope='official' LIMIT 1").fetchone()
        if not row:
            pytest.skip("测试库无 official 技能")
        r = client.get(f"/api/skills/{row[0]}/sub", headers=_tk_headers())
        assert r.status_code == 200, r.text

    def test_sub_get_unauthorized_third_party_403(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        third, _ = _jwt_headers()
        r = client.get(f"/api/skills/{sid}/sub/sub-a", headers=third)
        assert r.status_code == 403, (
            f"sub get 未按 detail 同谓词拒绝第三方: {r.status_code} {r.text[:200]}")
        detail = r.json()["detail"]
        assert detail["code"] == 403
        assert "上传者" in detail["message"], f"403 缺可执行指引: {detail}"
        assert detail.get("required") and detail.get("hint"), f"403 缺 required/hint: {detail}"

    def test_sub_get_authorized_caller_200(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        r = client.get(f"/api/skills/{sid}/sub/sub-a", headers=_tk_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["name"] == "sub-a", body
        assert "子技能" in body["content"], body

    def test_unknown_scope_list_readable_false_matches_detail_403(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        with db_lock:
            db.execute("UPDATE skill SET scope='all' WHERE id=?", (sid,))
            db.commit()
        r = client.get("/api/skills?scope=all", headers=_tk_headers())
        assert r.status_code == 200, r.text
        item = next((s for s in r.json()["skills"] if s["id"] == sid), None)
        assert item is not None, "scope=all 列表未包含脏行"
        assert item["readable"] is False
        assert item["access"] == "none", item
        d = client.get(f"/api/skills/by-id/{sid}", headers=_tk_headers())
        assert d.status_code == 403, f"list readable=false 但 detail 非 403: {d.status_code}"

    def test_list_access_annotation_prefetches_once_per_request(self, monkeypatch):
        _upload_repo_skill(_tk_headers(), "issue4018-n1-a")
        _upload_repo_skill(_tk_headers(), "issue4018-n1-b")
        from src.domains.mgmt.user import db as user_db
        from src.domains.runtime import public as rt
        calls = {"user_repos": 0, "created_by": 0}
        orig_repos, orig_read = user_db.get_user_repos, rt.read_one_any

        def _count_repos(uid):
            calls["user_repos"] += 1
            return orig_repos(uid)

        def _count_read(name, params=()):
            if name == "skill_created_by":
                calls["created_by"] += 1
            return orig_read(name, params)

        monkeypatch.setattr(user_db, "get_user_repos", _count_repos)
        monkeypatch.setattr(rt, "read_one_any", _count_read)
        third, _ = _jwt_headers()
        r = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=third)
        assert r.status_code == 200, r.text
        assert len(r.json()["skills"]) >= 2, r.json()
        assert calls["user_repos"] <= 1, f"list 逐行查 get_user_repos（N+1）: {calls}"
        assert calls["created_by"] <= 1, f"list 逐行查 skill_created_by（N+1）: {calls}"


_SKILLS_CONTRACT_OPS = [
    ("/api/skills", "get"),
    ("/api/skills/by-id/{skill_id}", "get"),
    ("/api/skills/by-id/{skill_id}/versions", "get"),
    ("/api/skills/by-id/{skill_id}/files", "get"),
    ("/api/skills/by-id/{skill_id}/related", "get"),
    ("/api/skills/by-id/{skill_id}/comments", "get"),
    ("/api/skills/by-id/{skill_id}/download", "get"),
    ("/api/skills/{skill_id}/sub", "get"),
    ("/api/skills/{skill_id}/sub/{sub_name}", "get"),
]


class TestIssue4018ContractParamDescriptions:

    def test_skills_family_params_have_description(self):
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        spec = resp.json()
        empty = []
        for path, method in _SKILLS_CONTRACT_OPS:
            op = spec["paths"].get(path, {}).get(method)
            assert op, f"契约缺 {method} {path}"
            for p in op.get("parameters", []):
                if not (p.get("description") or "").strip():
                    empty.append(f"{path} :: {p['name']}")
        assert not empty, f"skills 端点族仍有裸 parameter（缺 description）: {empty}"

    def test_skills_list_doc_declares_dual_token_scope(self):
        from pathlib import Path
        doc = Path(__file__).resolve().parents[2] / "help" / "api" / "05-skills.md"
        text = doc.read_text(encoding="utf-8")
        start = text.index("## GET /api/skills —")
        nxt = text.find("\n## ", start + 1)
        section = text[start:] if nxt == -1 else text[start:nxt]
        assert "dual" in section, "05-skills.md 列表段未声明 dual（tk_ 可调）"
        assert "user_only" not in section, "05-skills.md 列表段仍误标 user_only（tk_→403）"

    def test_help_api_skills_doc_declares_readable_flag(self):
        from pathlib import Path
        doc = Path(__file__).resolve().parents[2] / "help" / "api" / "05-skills.md"
        text = doc.read_text(encoding="utf-8")
        start = text.index("## GET /api/skills —")
        nxt = text.find("\n## ", start + 1)
        section = text[start:] if nxt == -1 else text[start:nxt]
        assert "readable" in section, "05-skills.md 列表段缺 readable 出参声明"
        assert "access" in section, "05-skills.md 列表段缺 access 出参声明"
