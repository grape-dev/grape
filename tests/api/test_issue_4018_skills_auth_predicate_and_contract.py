"""Issue #4018：skills list/sub list 与 by-id 族读授权谓词统一 + 契约参数 description 补齐。

Seam（公开接口，见 Issue 评论 seam 协商）：
- 1A: GET /api/skills —— tk_ 会话 list --repo owner/repo --scope repo 返回的每一条
      repo 技能项显式携带 access/readable 标注，且 readable 与 detail 实际结果一致
      （消除「list 200 / detail 族 403」谓词分裂：调用方读 list 即可判定，无需试探）。
- 1B: GET /api/skills/by-id/{id} / versions / files / related —— list 项 readable=True
      的 id 全部 2xx；readable=False 的 id（无权第三方视角）全 403（与 #3924 口径一致）。
- 1C: GET /api/skills/{skill_id}/sub（sub list）—— 可读性与 detail 一致：无权第三方
      403（#4018 前该端点无授权校验）；tk_ 上传者/仓库管理者 200。
- 2A: /openapi.json 契约断言 —— skills 端点族全部查询/路径参数 description 非空，
      不再回落裸 `parameter <name>`。
"""
import io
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
from src.api import auth_token  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.storage import StorageBackend  # noqa: E402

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


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{_SKILL}/SKILL.md",
                    f"---\nname: {_SKILL}\nversion: 1.0.0\ndescription: 4018 predicate test\n---\n\n## 场景\n测试")
        zf.writestr(f"{_SKILL}/references/design.md", "# Design\n参考")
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


def _upload_repo_skill(headers) -> int:
    r = client.post("/api/skills/upload",
                    files={"file": (f"{_SKILL}.zip", _zip_bytes())},
                    data={"agent_type": "coding", "scope": "repo", "repo": _REPO,
                          "summary": "4018 测试摘要"},
                    headers=headers)
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo'",
                         (_SKILL,)).fetchone()
    assert row, "repo 技能记录缺失"
    return row[0]


def _skill_id() -> int:
    with db_lock:
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo'",
                         (_SKILL,)).fetchone()
    return row[0] if row else None


class TestIssue4018PredicateUnity:
    """切片 1：list/sub list 与 by-id 族同一读授权谓词 + list 显式可读性标注。"""

    # Seam 1A：tk_ 会话（绑定仓库与技能归属一致）list --repo --scope repo
    # 返回项显式携带 access/readable，且 readable=True 与 detail 实际 200 一致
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

    # Seam 1A（对照）：无权第三方视角——list 可见（既有可见性过滤不收紧）但
    # readable=False / access=none，调用方无需试探 detail 即可判定
    def test_list_item_carries_readable_false_for_unauthorized_third_party(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        headers, _ = _jwt_headers()  # 与仓库无关的登录用户
        r = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=headers)
        assert r.status_code == 200, r.text
        items = [s for s in r.json()["skills"] if s["id"] == sid]
        assert items, "第三方按既有可见性仍可见（本单不收紧 list）"
        item = items[0]
        assert item["readable"] is False
        assert item.get("access") == "none", item

    # Seam 1B：谓词一致性——list 返回的每一条 id，by-id 族四端点响应码与
    # readable 标注一致（readable=True → 全 2xx；readable=False → 全 403）
    def test_by_id_family_status_matches_list_readable_flag(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        third, _ = _jwt_headers()
        # 第三方：list readable=False → by-id 族全 403
        lr = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=third)
        flagged = {s["id"]: s["readable"] for s in lr.json()["skills"]}
        assert flagged.get(sid) is False
        for sub in ("", "/versions", "/files", "/related"):
            r = client.get(f"/api/skills/by-id/{sid}{sub}", headers=third)
            assert r.status_code == 403, f"readable=False 但 by-id{sub or ''} 非 403: {r.status_code}"
        # tk_ 上传者/绑定仓库会话：list readable=True → by-id 族全 2xx
        lr2 = client.get(f"/api/skills?repo={_REPO_FULL}&scope=repo", headers=_tk_headers())
        flagged2 = {s["id"]: s["readable"] for s in lr2.json()["skills"]}
        assert flagged2.get(sid) is True
        for sub in ("", "/versions", "/files", "/related"):
            r = client.get(f"/api/skills/by-id/{sid}{sub}", headers=_tk_headers())
            assert r.status_code == 200, f"readable=True 但 by-id{sub or ''} 非 200: {r.status_code} {r.text[:200]}"

    # Seam 1B（official 对照）：official 技能 access=official/readable=True，detail 200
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

    # Seam 1C：sub list 可读性与 detail 一致——无权第三方 403（修复前该端点无授权校验）
    def test_sub_list_unauthorized_third_party_403(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        third, _ = _jwt_headers()
        r = client.get(f"/api/skills/{sid}/sub", headers=third)
        assert r.status_code == 403, f"sub list 未按 detail 同谓词拒绝第三方: {r.status_code}"
        assert "上传者" in r.json()["detail"]["message"]

    # Seam 1C（对照）：tk_ 上传者/绑定仓库会话 sub list 200，官方技能 sub list 200
    def test_sub_list_authorized_caller_200(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        r = client.get(f"/api/skills/{sid}/sub", headers=_tk_headers())
        assert r.status_code == 200, r.text

    # Seam 1C（回归）：official 技能 sub list 不受影响
    def test_sub_list_official_skill_200(self):
        with db_lock:
            row = db.execute("SELECT id FROM skill WHERE scope='official' LIMIT 1").fetchone()
        if not row:
            pytest.skip("测试库无 official 技能")
        r = client.get(f"/api/skills/{row[0]}/sub", headers=_tk_headers())
        assert r.status_code == 200, r.text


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
    """切片 2：skills 端点族契约参数 description 非空（--help 不再裸 parameter <name>）。"""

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

    def test_help_api_skills_doc_declares_readable_flag(self):
        """help/api/05-skills.md 技能列表段声明 access/readable 出参口径（防文档回退）。"""
        from pathlib import Path
        doc = Path(__file__).resolve().parents[2] / "help" / "api" / "05-skills.md"
        text = doc.read_text(encoding="utf-8")
        start = text.index("## GET /api/skills —")
        nxt = text.find("\n## ", start + 1)
        section = text[start:] if nxt == -1 else text[start:nxt]
        assert "readable" in section, "05-skills.md 列表段缺 readable 出参声明"
        assert "access" in section, "05-skills.md 列表段缺 access 出参声明"
