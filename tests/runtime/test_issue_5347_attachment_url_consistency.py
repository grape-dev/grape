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

import src.domains.runtime.issues_center as ic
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


def test_pending_redirect_cache_overflow_evicts_oldest_half(monkeypatch):
    """溢出时按插入序淘汰最旧一半，而非清到只剩最新 1 条（I-5 回归）。"""
    cache = {}
    monkeypatch.setattr(ic, "_PENDING_REDIRECT_CACHE", cache)
    for i in range(ic._PENDING_REDIRECT_CACHE_MAX + 1):
        ic._pending_redirect_cache_put(f"o/r/f{i}", "https://grape.test/a")
        assert len(cache) <= ic._PENDING_REDIRECT_CACHE_MAX
    # 1025 条插入后收敛到约 512（1025-1025//2=513），而非清到只剩 1 条。
    assert len(cache) == (ic._PENDING_REDIRECT_CACHE_MAX + 1) - \
        (ic._PENDING_REDIRECT_CACHE_MAX + 1) // 2
    assert f"o/r/f{ic._PENDING_REDIRECT_CACHE_MAX}" in cache
    assert "o/r/f0" not in cache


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

        def update_issue_body(self, number, body, title="", timeout=30):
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


def test_repair_retries_after_transient_failure(monkeypatch, tmp_path):
    """瞬时写失败不得记 seen：下一次仍可重试并最终回写成功。"""
    import src.domains.mgmt.public as pub
    import src.domains.runtime.vcs.api_client as vac

    ic._ATTACH_BODY_REPAIR_SEEN.clear()
    ic._ATTACH_BODY_REPAIR_INFLIGHT.clear()
    _patch_local(monkeypatch, tmp_path)
    pending_body = (f"正文\n\n## 附件\n[a.txt]({BASE}/static/issue_attachments/"
                    f"{OWNER}/{REPO}/pending/retry.txt)")
    state = {"n": 0}

    class FakeClient:
        def __init__(self, provider, token, owner, repo):
            pass

        def get_issue(self, number):
            return {"title": "T", "body": pending_body}

        def update_issue_body(self, number, body, title="", timeout=30):
            state["n"] += 1
            if state["n"] == 1:
                return {"error": "transient_upstream"}
            return {}

    monkeypatch.setattr(vac, "VcsApiClient", FakeClient)
    monkeypatch.setattr(pub, "get_repo_token_with_refresh", lambda repo_key="": "tok")
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url", lambda: BASE)

    _rk = "gitcode:%s/%s" % (OWNER, REPO)
    assert ic.repair_issue_pending_attachment_links(_rk, OWNER, REPO, 85) is False
    assert (_rk, "85") not in ic._ATTACH_BODY_REPAIR_SEEN
    assert ic.repair_issue_pending_attachment_links(_rk, OWNER, REPO, 85) is True
    assert state["n"] == 2


def test_create_task_persisted_body_matches_attachment_list(monkeypatch, tmp_path):
    """端到端：create_task_via_issue 回写的正文 URL 与附件列表 URL 完全同源。"""
    import src.domains.runtime.vcs.api_client as vac
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue

    _patch_local(monkeypatch, tmp_path)
    # 建单前附件先在 pending/（建单时迁移到 <issue_number>/ 并回写正文）
    ic._attach_save(OWNER, REPO, "pending", "e2e.txt", b"hi")

    monkeypatch.setattr(ic, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr(ic, "_create_issue_unified", lambda *a, **k: {"number": 501})
    monkeypatch.setattr(ic, "_find_open_issue_by_title", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_repo_scene", lambda *a, **k: "")
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})

    captured = {}

    def _fake_update(self, number, body, title="", timeout=30):
        captured["number"] = number
        captured["body"] = body
        captured["title"] = title
        return {}

    monkeypatch.setattr(vac.VcsApiClient, "update_issue_body", _fake_update)

    user = {"id": 1, "username": "u5347", "auth_type": "internal", "token": "tok5347"}
    body = TaskCreateBody(repo_key=f"{OWNER}/{REPO}", title="附件正文一致",
                          description="正文内容", scene_id="")
    asyncio.run(create_task_via_issue(body, user))

    list_urls = [a["url"] for a in ic._attach_list(OWNER, REPO, 501)]
    assert captured["number"] == 501
    assert captured["title"] == "附件正文一致"
    assert list_urls, "附件应已从 pending/ 迁移到 501/"
    assert "/pending/" not in captured["body"]
    for u in list_urls:
        assert u in captured["body"], "正文 URL 必须与附件列表 URL 逐条一致"


def test_git_repo_get_issue_rewrites_pending_body(monkeypatch, tmp_path):
    """直接读 VCS 正文（不经附件列表）时 pending/ 链接即改写为正式归档 URL。"""
    import src.api.git_repo_api as gra

    _patch_local(monkeypatch, tmp_path)
    pending_body = (f"正文\n\n## 附件\n[a.txt]({BASE}/static/issue_attachments/"
                    f"{OWNER}/{REPO}/pending/direct.txt)")
    monkeypatch.setattr(gra, "_vcs_req", lambda *a, **k: {
        "number": 85, "title": "T", "body": pending_body})
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")

    out = gra.get_issue(OWNER, REPO, 85, user={"id": 1, "auth_type": "internal"}, p="gitcode")
    assert "/pending/" not in out["body"]
    assert _local_url(85, "direct.txt") in out["body"]


def test_update_issue_body_signature_matches_callers():
    """P0-1 防再犯：真实签名必须含 title/timeout（双定义遮蔽会破坏调用点）。"""
    import inspect
    import src.domains.runtime.vcs.api_client as vac
    params = list(inspect.signature(vac.VcsApiClient.update_issue_body).parameters)
    assert params == ["self", "issue_number", "body", "title", "timeout"], params

def test_real_client_update_issue_body_accepts_title_kw(monkeypatch):
    """P0-1 回写路径恢复证据：真实 VcsApiClient 直调 ``title=`` 不抛 TypeError。

    双定义时期运行时绑定 D41/S61 版（无 title 形参），本用例会 TypeError；
    合并后走真实方法分支（gitcode 卡：issue_write_form=repo_path JSON 路径）。
    """
    import src.domains.runtime.vcs.api_client as vac

    c = vac.VcsApiClient("gitcode", "tok", OWNER, REPO)
    captured = []
    monkeypatch.setattr(c, "_request",
                        lambda method, path, data=None, timeout=30, **kw:
                        (captured.append((method, path, data, kw)), {})[1])
    resp = c.update_issue_body(85, "new body", title="T")
    assert resp == {}
    method, path, data, kw = captured[0]
    assert method == "PATCH" and "/issues/85" in path
    assert data["body"] == "new body" and data["title"] == "T"


def test_real_client_gitee_form_early_exit(monkeypatch):
    """合并版保留 D41/S61 v5 form 早退：title 回取不可用时不发写请求。"""
    import src.domains.runtime.vcs.api_client as vac

    c = vac.VcsApiClient("gitee", "tok", OWNER, REPO)
    sent = []
    monkeypatch.setattr(c, "_request",
                        lambda method, path, data=None, timeout=30, **kw:
                        (sent.append((method, path, data)), {})[1])
    monkeypatch.setattr(c, "get_issue", lambda n, timeout=30: {"error": "boom"})
    resp = c.update_issue_body(85, "new body", title="")
    assert resp["error"] == "issue_title_unavailable"
    assert sent == [], "title 不可用时不得发写请求"
