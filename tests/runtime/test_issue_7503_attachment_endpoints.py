"""Issue #7503：issues 附件三端点契约暴露 + 写面归属校验/审计回归。

覆盖验收面：
- 契约存在性：三个 operationId 进 /openapi.json（写面 user_only，代理 dual），
  serve_chat_file 仍收录（回归不漂移）
- 写面归属：跨仓 pre-upload / pre-delete → 403；非法文件名/穿越 → 400
- 写成功审计：pre-upload / pre-delete 各落一条 issue_attachment_* 审计行
- 代理读：短 TTL 签名 200；无签名且未认证 401
- `grape_` 真值：真实 API Key 通道下代理读 200、pending 写闭环（落盘→删除）并清理、
  跨仓写 403
"""
import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.api.deps import get_current_user_or_api_key, get_user_or_none
from src.api.main import app

USER = {"id": 990751, "username": "u7503", "auth_type": "jwt"}
MANAGED_REPO = "gitcode:grape-dev/grape"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_overrides():
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    app.dependency_overrides.pop(get_user_or_none, None)


@pytest.fixture
def allow_repo(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos",
                        lambda user_id, *a, **k: [{"repo_key": MANAGED_REPO}])


def _as_user() -> None:
    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(USER)


def _patch_proxy_download(monkeypatch, content=b"payload"):
    import src.domains.runtime.vcs.api_client as vcs
    monkeypatch.setattr(vcs, "_download_user_attachment_file",
                        lambda url, token, **kw: {"content": content,
                                                  "content_type": "text/markdown"})
    monkeypatch.setattr("src.domains.mgmt.public.get_gitcode_token",
                        lambda repo_key="": "tk-test")


# ---------- 契约存在性 ----------

def test_contract_lists_attachment_operations(client):
    schema = client.get("/openapi.json").json()
    expected = {
        ("post", "/api/issues/attachments/pre-upload"): ("pre_upload_attachment", "user_only"),
        ("delete", "/api/issues/attachments/pre-upload/{filename}"): (
            "pre_delete_attachment", "user_only"),
        ("get", "/api/issues/{owner}/{repo}/comment-attachments/proxy"): (
            "proxy_comment_attachment", "dual"),
    }
    for (method, path), (op_id, scope) in expected.items():
        op = schema["paths"][path][method]
        assert op["operationId"] == op_id
        assert op["x-token-scope"] == scope
        assert op["summary"]
        assert {"apiKey": []} in op["security"]
    # 第 4 个端点 serve_chat_file 已收录，本单回归不漂移
    assert schema["paths"]["/api/chat/file/{conv_id}/{filename}"]["get"]["operationId"] \
        == "serve_chat_file"


# ---------- 写面归属与文件名校验 ----------

def test_pre_upload_cross_repo_forbidden(client, allow_repo):
    _as_user()
    r = client.post("/api/issues/attachments/pre-upload",
                    params={"repo_key": "gitcode:other/repo"},
                    files={"file": ("spec.md", b"x", "text/markdown")})
    assert r.status_code == 403, r.text


def test_pre_delete_cross_repo_forbidden(client, allow_repo):
    _as_user()
    r = client.delete("/api/issues/attachments/pre-upload/" + "a" * 32 + ".md",
                      params={"repo_key": "gitcode:other/repo"})
    assert r.status_code == 403, r.text


def test_pre_delete_rejects_illegal_filename(client, allow_repo):
    _as_user()
    r = client.delete("/api/issues/attachments/pre-upload/not-a-uuid.md",
                      params={"repo_key": MANAGED_REPO})
    assert r.status_code == 400, r.text


def test_pre_delete_rejects_path_traversal_direct():
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import pre_delete_attachment
    with pytest.raises(HTTPException) as exc:
        pre_delete_attachment("../evil.md", repo_key=MANAGED_REPO, user=dict(USER))
    assert exc.value.status_code == 400


def test_pre_upload_rejects_unsupported_extension(client, allow_repo):
    _as_user()
    r = client.post("/api/issues/attachments/pre-upload",
                    params={"repo_key": MANAGED_REPO},
                    files={"file": ("evil.exe", b"x", "application/octet-stream")})
    assert r.status_code == 400, r.text


# ---------- 写成功审计 ----------

def test_pre_upload_success_audits(client, allow_repo, monkeypatch):
    _as_user()
    import src.domains.runtime.routes.tasks as tasks
    monkeypatch.setattr(tasks, "_attach_save",
                        lambda owner, repo, dir_name, filename, content: "http://srv/x")
    events = []
    monkeypatch.setattr("src.domains.mgmt.public.log_audit",
                        lambda event_type, **kw: events.append((event_type, kw)))
    r = client.post("/api/issues/attachments/pre-upload",
                    params={"repo_key": MANAGED_REPO},
                    files={"file": ("spec.md", b"abc", "text/markdown")})
    assert r.status_code == 200, r.text
    assert events and events[-1][0] == "issue_attachment_pre_uploaded"
    assert events[-1][1]["detail"]["repo_key"] == MANAGED_REPO


def test_pre_delete_success_audits(client, allow_repo, monkeypatch):
    _as_user()
    import src.domains.runtime.routes.tasks as tasks
    monkeypatch.setattr(tasks, "_attach_delete", lambda owner, repo, dir_name, filename: True)
    events = []
    monkeypatch.setattr("src.domains.mgmt.public.log_audit",
                        lambda event_type, **kw: events.append((event_type, kw)))
    filename = "b" * 32 + ".md"
    r = client.delete("/api/issues/attachments/pre-upload/" + filename,
                      params={"repo_key": MANAGED_REPO})
    assert r.status_code == 200, r.text
    assert events and events[-1][0] == "issue_attachment_pre_deleted"
    assert events[-1][1]["detail"]["filename"] == filename


# ---------- 评论附件代理读 ----------

def test_proxy_accepts_valid_signature(client, monkeypatch):
    import src.domains.runtime.vcs.api_client as vcs
    _patch_proxy_download(monkeypatch, b"signed")
    url = "https://gitcode.com/user-attachments/files/1/spec.md"
    exp, sig = vcs.sign_comment_attachment_proxy("grape-dev", "grape", url)
    app.dependency_overrides[get_user_or_none] = lambda: None
    r = client.get("/api/issues/grape-dev/grape/comment-attachments/proxy",
                   params={"url": url, "exp": exp, "sig": sig})
    assert r.status_code == 200, r.text
    assert r.content == b"signed"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_proxy_requires_auth_without_signature(client):
    app.dependency_overrides[get_user_or_none] = lambda: None
    r = client.get("/api/issues/grape-dev/grape/comment-attachments/proxy",
                   params={"url": "https://gitcode.com/user-attachments/files/1/spec.md"})
    assert r.status_code == 401, r.text


def test_proxy_rejects_foreign_url(client):
    app.dependency_overrides[get_user_or_none] = lambda: None
    r = client.get("/api/issues/grape-dev/grape/comment-attachments/proxy",
                   params={"url": "https://evil.example/user-attachments/files/1/x.md"})
    assert r.status_code == 400, r.text


# ---------- `grape_` 真值：真实 API Key 通道 ----------

@pytest.fixture
def real_api_key(monkeypatch):
    from src.kernel.auth_sdk import auth_token
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    from src.kernel.session_manager import db, db_lock

    acc = create_grape_account("u7503_" + uuid.uuid4().hex[:10], "", "pw")
    uid = acc["id"]
    key = auth_token.generate_api_token(uid, name="i7503-" + uuid.uuid4().hex[:10])
    assert key and key["token"].startswith("grape_")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  ("gitcode:grape7503/probe", "grape7503", "probe", "grape7503/probe"))
        c.execute("INSERT OR REPLACE INTO user_repos "
                  "(user_id, repo_key, owner, name) VALUES (?,?,?,?)",
                  (uid, "gitcode:grape7503/probe", "grape7503", "probe"))
        db.commit()
    try:
        yield key["token"], uid
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
                      (uid, "gitcode:grape7503/probe"))
            c.execute("DELETE FROM managed_repos WHERE repo_key=?",
                      ("gitcode:grape7503/probe",))
            c.execute("DELETE FROM api_tokens WHERE id=?", (key["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()


def test_grape_api_key_read_write_roundtrip(client, real_api_key, monkeypatch):
    token, uid = real_api_key
    headers = {"Authorization": f"Bearer {token}"}
    _patch_proxy_download(monkeypatch, b"via-key")

    # 读：无签名、有仓库归属的真实 API Key → 200
    r = client.get("/api/issues/grape7503/probe/comment-attachments/proxy",
                   headers=headers,
                   params={"url": "https://gitcode.com/user-attachments/files/1/spec.md"})
    assert r.status_code == 200, r.text
    assert r.content == b"via-key"

    # 写：落盘 → 删除闭环（真实 _attach_save/_attach_delete，仅本地存储降级）
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_storage", lambda: None)
    from src.domains.runtime.issues_center import _attach_base_dir
    pending_dir = _attach_base_dir("grape7503", "probe", "pending")
    try:
        r = client.post("/api/issues/attachments/pre-upload",
                        headers=headers,
                        params={"repo_key": "gitcode:grape7503/probe"},
                        files={"file": ("spec.md", b"abc", "text/markdown")})
        assert r.status_code == 200, r.text
        safe_name = r.json()["safe_name"]
        assert os.path.isfile(os.path.join(pending_dir, safe_name))

        r = client.delete("/api/issues/attachments/pre-upload/" + safe_name,
                          headers=headers,
                          params={"repo_key": "gitcode:grape7503/probe"})
        assert r.status_code == 200, r.text
        assert not os.path.exists(os.path.join(pending_dir, safe_name))
    finally:
        import shutil
        shutil.rmtree(pending_dir, ignore_errors=True)

    # 越权：同一 Key 写未托管仓库 → 403
    r = client.post("/api/issues/attachments/pre-upload",
                    headers=headers,
                    params={"repo_key": "gitcode:grape7503/other"},
                    files={"file": ("spec.md", b"abc", "text/markdown")})
    assert r.status_code == 403, r.text

    # 审计：两条写操作均已落库（EVENT_TYPES 未登记会被静默丢弃）
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        rows = db.cursor().execute(
            "SELECT event_type FROM audit_logs WHERE operator_id=? "
            "AND event_type IN ('issue_attachment_pre_uploaded','issue_attachment_pre_deleted')",
            (str(uid),)).fetchall()
    assert {row[0] for row in rows} == {
        "issue_attachment_pre_uploaded", "issue_attachment_pre_deleted"}