"""Issue #5347：附件 URL 单一同源 + 历史 pending/ 链接兼容回归。

缺陷：正文附件链接在附件归档到 ``<issue_number>/`` 后仍指向 ``pending/``，
下载报 NoSuchKey 404；附件列表接口返回的却是正式归档路径。

看护点：
1. `_attach_save` / `_attach_list` 均经 `_attach_url` 生成 URL（单一生成口）；
2. 正文回写后 URL 与列表接口路径口径一致；
3. 旧 `pending/` 链接（平台相对路径 / OBS 签名 URL）可回写为正式路径；
4. 历史 `pending/` 请求可 302 重定向到正式归档 URL。
"""
import asyncio
import inspect
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import src.api.issues_center as ic
import src.api.server_common as sc

OWNER = "own5347"
REPO = "repo5347"
BASE = "https://grape.test"


def _patch_local(monkeypatch, tmp_path):
    monkeypatch.setattr(ic, "WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url", lambda: BASE)


class _FakeObs:
    def __init__(self):
        self.objects = {}

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}?Expires={expires}"

    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        items = [{"key": k, "size": len(v)}
                 for k, v in self.objects.items() if k.startswith(prefix)]
        return items, None

    def list_keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]


def _local_url(issue_number, filename):
    return f"{BASE}/static/issue_attachments/{OWNER}/{REPO}/{issue_number}/{filename}"


def test_save_and_list_share_single_url_source(monkeypatch, tmp_path):
    """新建附件：保存返回值与列表接口 URL 完全一致（本地降级路径）。"""
    _patch_local(monkeypatch, tmp_path)
    url = ic._attach_save(OWNER, REPO, 85, "a.txt", b"hi")
    assert url == _local_url(85, "a.txt")
    atts = ic._attach_list(OWNER, REPO, 85)
    assert [a["url"] for a in atts] == [url]
    # 单一生成口：保存/列表都必须复用 _attach_url，禁止各自拼路径
    assert "_attach_url(" in inspect.getsource(ic._attach_save)
    assert "_attach_url(" in inspect.getsource(ic._attach_list)


def test_obs_save_and_list_share_same_object_key(monkeypatch):
    """OBS 路径：保存与列表签名 URL 的 path 指向同一对象键。"""
    fake = _FakeObs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    url = ic._attach_save(OWNER, REPO, 85, "b.png", b"x")
    atts = ic._attach_list(OWNER, REPO, 85)
    save_path = url.split("?", 1)[0]
    list_path = atts[0]["url"].split("?", 1)[0]
    assert save_path == list_path
    assert save_path.endswith(ic._attach_obs_key(OWNER, REPO, 85, "b.png"))


def test_rewrite_pending_platform_url_to_archive(monkeypatch, tmp_path):
    """历史平台相对路径形态的 pending/ 链接回写为正式归档路径。"""
    _patch_local(monkeypatch, tmp_path)
    body = (f"正文\n\n## 附件\n[a.txt]({BASE}/static/issue_attachments/"
            f"{OWNER}/{REPO}/pending/abc.txt)")
    out = ic.rewrite_pending_attachment_urls(body, OWNER, REPO, 85)
    assert "/pending/" not in out
    assert _local_url(85, "abc.txt") in out


def test_rewrite_pending_obs_signed_url_to_archive(monkeypatch):
    """历史 OBS 签名 URL 形态的 pending/ 链接回写为正式归档签名 URL。"""
    fake = _FakeObs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    pending_key = ic._attach_obs_key(OWNER, REPO, "pending", "abc.png")
    signed = f"https://obs.example/{pending_key}?Signature=xxx"
    out = ic.rewrite_pending_attachment_urls(signed, OWNER, REPO, 85)
    assert "/pending/" not in out
    assert out.split("?", 1)[0].endswith(ic._attach_obs_key(OWNER, REPO, 85, "abc.png"))


def test_rewrite_keeps_other_repo_links(monkeypatch, tmp_path):
    """非本仓库的 pending/ 链接不得误改。"""
    _patch_local(monkeypatch, tmp_path)
    other = (f"{BASE}/static/issue_attachments/other/repo/pending/abc.txt")
    assert ic.rewrite_pending_attachment_urls(other, OWNER, REPO, 85) == other


def test_resolve_pending_redirect_local(monkeypatch, tmp_path):
    """历史 pending/filename 请求可解析到正式归档 URL。"""
    _patch_local(monkeypatch, tmp_path)
    ic._attach_save(OWNER, REPO, 85, "legacy.txt", b"data")
    target = ic.resolve_pending_attachment_redirect(OWNER, REPO, "legacy.txt")
    assert target == _local_url(85, "legacy.txt")
    assert ic.resolve_pending_attachment_redirect(OWNER, REPO, "missing.txt") is None


def test_static_pending_request_returns_302(monkeypatch, tmp_path):
    """旧 pending/ 静态请求经 302 到达正式归档路径。"""
    target = "https://grape.test/static/issue_attachments/%s/%s/85/x.txt" % (OWNER, REPO)
    monkeypatch.setattr(ic, "resolve_pending_attachment_redirect",
                        lambda owner, repo, filename: target)
    app = sc.IssueAttachmentStaticFiles(directory=str(tmp_path))
    resp = asyncio.run(app.get_response(
        f"{OWNER}/{REPO}/pending/x.txt", {"type": "http", "method": "GET"}))
    assert resp.status_code == 302
    assert resp.headers["location"] == target


def test_repair_issue_pending_links_rewrites_vcs_body(monkeypatch):
    """历史 Issue 正文抓到 pending/ 链接时回写正式归档路径，且每单只尝试一次。"""
    import src.domains.mgmt.public as pub
    import src.domains.runtime.vcs.api_client as vac

    ic._ATTACH_BODY_REPAIR_SEEN.clear()
    updates = []
    pending_body = (f"正文\n\n## 附件\n[a.txt]({BASE}/static/issue_attachments/"
                    f"{OWNER}/{REPO}/pending/old.txt)")

    class FakeClient:
        def __init__(self, provider, token, owner, repo):
            pass

        def get_issue(self, number):
            return {"title": "T", "body": pending_body}

        def update_issue_body(self, number, body, title=""):
            updates.append((number, body, title))
            return {}

    monkeypatch.setattr(vac, "VcsApiClient", FakeClient)
    monkeypatch.setattr(pub, "get_repo_token_with_refresh", lambda repo_key="": "tok")
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url", lambda: BASE)

    assert ic.repair_issue_pending_attachment_links(
        "gitcode:%s/%s" % (OWNER, REPO), OWNER, REPO, 85) is True
    assert len(updates) == 1
    num, body, title = updates[0]
    assert num == 85 and title == "T"
    assert "/pending/" not in body
    assert _local_url(85, "old.txt") in body
    # 进程内二次调用直接短路
    assert ic.repair_issue_pending_attachment_links(
        "gitcode:%s/%s" % (OWNER, REPO), OWNER, REPO, 85) is False
