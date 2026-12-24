"""Issue #3924：repo 级技能上传后 skills detail/files 403 读回修复。

Seam（公开接口）：
- A: GET /api/skills/by-id/{id} —— tk_ 会话 token 上传 repo 技能后同凭据读回 200
- B: GET /api/skills/by-id/{id}/files?repo=<owner/repo> —— 同凭据文件清单 200 且与包内一致
- C: 无权第三方仍 403，且 403 响应体含可执行指引（所需角色/凭据类型/替代通道）；
  versions/related 兄弟端点（共用 _ensure_skill_access）同 403+指引
- D（回归）: user_repos 管理者 detail/files 仍 200，既有行为不回退
- E（QA 复审补档）: JWT / grape_ API Key 上传者（created_by=真实 uid）读回 200——
  created_by 归属分支独立于成员关系（上传者无 user_repos 行也放行）
- F（QA 复审补档）: tk_ + 显式 repo 参数解析不等于归属仓库 → 403（防跨仓探测）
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
from src.kernel.auth_sdk import auth_token  # noqa: E402
import src.kernel.auth_sdk.auth_token as _auth_token_impl  # noqa: E402  # canonical（src.kernel.auth_sdk.auth_token 是 sys.modules 别名）
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.storage import StorageBackend  # noqa: E402

client = TestClient(app)

_REPO = "gitcode:dev3924/repo-a"
_REPO_FULL = "dev3924/repo-a"
_SKILL = "issue3924-readback"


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
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue3924%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's3924_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't3924_%'")
        db.commit()
        # 写路径 _resolve_repo_key(strict) 依赖 managed_repos 行确定 repo_key 归属
        c.execute("INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name) "
                  "VALUES (?, 'dev3924', 'repo-a')", (_REPO,))
        db.commit()
    yield fake
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue3924%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's3924_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't3924_%'")
        db.commit()


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{_SKILL}/SKILL.md",
                    f"---\nname: {_SKILL}\nversion: 1.0.0\ndescription: 3924 readback test\n---\n\n## 场景\n测试")
        zf.writestr(f"{_SKILL}/references/design.md", "# Design\n参考")
        zf.writestr(f"{_SKILL}/scripts/run.py", "print('ok')\n")
    return buf.getvalue()


def _tk_headers() -> dict:
    tok = auth_token.issue_session_token(
        session_key=f"s3924_{uuid.uuid4().hex[:8]}", repo_key=_REPO, agent_type="coding")
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers():
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    uname = f"t3924_{uuid.uuid4().hex[:6]}"
    uid = create_grape_account(uname, "", "test123")
    return {"Authorization": "Bearer " + create_access_token(uid["id"], uid["username"],
                                                             get_token_version(uid["id"]))}, uid["id"]


def _api_key_headers(uid: str) -> dict:
    """grape_ 用户级 API Key 头（QA 复审补档：授权矩阵第三档凭据）。

    generate_api_token 的 user_id 形参标注 int，但 api_tokens.user_id 列为 TEXT
    （D105 UUIDv7 主键直存），传 str uid 与生产路径一致且落库同型。
    """
    tok = _auth_token_impl.generate_api_token(uid, name=f"t3924_{uuid.uuid4().hex[:6]}")
    assert tok, "API Key 生成失败"
    return {"Authorization": f"Bearer {tok['token']}"}


def _upload_repo_skill(headers) -> dict:
    r = client.post("/api/skills/upload",
                    files={"file": (f"{_SKILL}.zip", _zip_bytes())},
                    data={"agent_type": "coding", "scope": "repo", "repo": _REPO,
                          "summary": "3924 测试摘要"},
                    headers=headers)
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.execute("SELECT id, owner_id FROM skill WHERE skill_name=? AND scope='repo'",
                         (_SKILL,)).fetchone()
    assert row, "repo 技能记录缺失"
    return {"id": row[0], "owner_id": row[1]}


def _skill_id() -> int:
    with db_lock:
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo'",
                         (_SKILL,)).fetchone()
    return row[0] if row else None


class TestIssue3924RepoSkillReadback:
    # Seam A：tk_ 上传者 detail 读回（bug 反馈环：修复前 403）
    def test_session_token_uploader_detail_readback(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        assert sid, "上传后应查到技能 id"
        r = client.get(f"/api/skills/by-id/{sid}", headers=_tk_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("content"), "detail content 非空"
        assert d.get("version"), "detail version 非空"

    # Seam B：tk_ 上传者 files 读回（带可选 repo 参数，清单与包内一致）
    def test_session_token_uploader_files_readback(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        assert sid
        r = client.get(f"/api/skills/by-id/{sid}/files?repo={_REPO_FULL}",
                        headers=_tk_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        paths = {f["path"] for f in d["files"]}
        assert paths == {"SKILL.md", "references/design.md", "scripts/run.py"}, paths

    # Seam D（回归）：user_repos 管理者 detail/files 仍 200
    def test_repo_manager_readback_not_regressed(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        headers, uid = _jwt_headers()
        with db_lock:
            db.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
                       "VALUES (?, ?, 'dev3924', 'repo-a', 1, 1)", (uid, _REPO))
            db.commit()
        r = client.get(f"/api/skills/by-id/{sid}", headers=headers)
        assert r.status_code == 200, r.text
        r2 = client.get(f"/api/skills/by-id/{sid}/files", headers=headers)
        assert r2.status_code == 200, r2.text

    # Seam C：无权第三方仍 403 + 403 响应体含可执行指引
    def test_unauthorized_third_party_403_with_guidance(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        headers, _ = _jwt_headers()  # 与仓库无关的登录用户
        r = client.get(f"/api/skills/by-id/{sid}", headers=headers)
        assert r.status_code == 403
        detail = r.json()["detail"]
        msg = detail.get("message", "")
        assert "上传者" in msg and ("管理" in msg or "成员" in msg), msg
        assert "tk_" in msg or "API Key" in msg or "凭据" in msg, msg
        assert "repo" in msg, "应包含替代通道（--repo 上下文重试）指引"

        r2 = client.get(f"/api/skills/by-id/{sid}/files", headers=headers)
        assert r2.status_code == 403
        assert "上传者" in r2.json()["detail"]["message"]

    # Seam C 补充：tk_ 绑定其他仓库 → 仍 403（防越界放宽）
    def test_session_token_other_repo_still_403(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        tok = auth_token.issue_session_token(
            session_key=f"s3924_other_{uuid.uuid4().hex[:6]}",
            repo_key="gitcode:dev3924/other-repo", agent_type="coding")
        r = client.get(f"/api/skills/by-id/{sid}",
                       headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 403

    # Seam C 兄弟端点：versions / related 共用 _ensure_skill_access，第三方同 403 且含指引
    # （QA 复审越界-可接受项：新口径扩散到三端点，此处在其中两个只读端点落测试）
    def test_sibling_versions_related_403_with_guidance(self):
        _upload_repo_skill(_tk_headers())
        sid = _skill_id()
        headers, _ = _jwt_headers()  # 与仓库无关的登录用户
        r1 = client.get(f"/api/skills/by-id/{sid}/versions", headers=headers)
        assert r1.status_code == 403
        assert "上传者" in r1.json()["detail"]["message"]
        r2 = client.get(f"/api/skills/by-id/{sid}/related", headers=headers)
        assert r2.status_code == 403
        assert "上传者" in r2.json()["detail"]["message"]

    # Seam E（QA 复审补档 a）：JWT 上传者本人读回 200——created_by 归属分支支配真实 uid，
    # 上传者无 user_repos 行（非成员）也应放行
    def test_jwt_uploader_created_by_readback(self):
        headers, uid = _jwt_headers()
        _upload_repo_skill(headers)
        sid = _skill_id()
        assert sid
        with db_lock:  # 语义钉死：上传者与仓库无成员关系，只能走 created_by 分支
            assert db.execute("SELECT COUNT(*) FROM user_repos WHERE user_id=? AND repo_key=?",
                              (uid, _REPO)).fetchone()[0] == 0
        assert db.execute("SELECT created_by FROM skill WHERE id=?", (sid,)).fetchone()[0] == uid
        r = client.get(f"/api/skills/by-id/{sid}", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json().get("content"), "detail content 非空"
        r2 = client.get(f"/api/skills/by-id/{sid}/files", headers=headers)
        assert r2.status_code == 200, r2.text

    # Seam E（QA 复审补档 a）：grape_ API Key 上传者本人读回 200（授权矩阵第三档凭据）
    def test_api_key_uploader_created_by_readback(self):
        headers, uid = _jwt_headers()
        _upload_repo_skill(headers)
        sid = _skill_id()
        assert sid
        ak = _api_key_headers(uid)
        r = client.get(f"/api/skills/by-id/{sid}", headers=ak)
        assert r.status_code == 200, r.text
        r2 = client.get(f"/api/skills/by-id/{sid}/files", headers=ak)
        assert r2.status_code == 200, r2.text

    # Seam F（QA 复审补档 b）：tk_ + 显式 repo 参数解析不等于归属仓库 → 403（防跨仓探测）
    def test_session_token_mismatched_explicit_repo_403(self):
        _upload_repo_skill(_tk_headers())   # 技能归属 _REPO = gitcode:dev3924/repo-a
        sid = _skill_id()
        assert sid
        # 显式 repo 指向另一托管仓库：tk_ 绑定仓库虽匹配归属仓，但显式上下文不等于归属仓
        r = client.get(f"/api/skills/by-id/{sid}/files?repo=dev3924/other-repo",
                       headers=_tk_headers())
        assert r.status_code == 403, r.text
        assert "上传者" in r.json()["detail"]["message"]
