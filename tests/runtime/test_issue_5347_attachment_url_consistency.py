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
    _patch_local(monkeypatch, tmp_path)
    url = ic._attach_save(OWNER, REPO, 85, "a.txt", b"hi")
    assert url == _local_url(85, "a.txt")
    atts = ic._attach_list(OWNER, REPO, 85)
    assert [a["url"] for a in atts] == [url]
    assert "_attach_url(" in inspect.getsource(ic._attach_save)
    assert "_attach_url(" in inspect.getsource(ic._attach_list)


def test_obs_save_and_list_share_same_object_key(monkeypatch):
    fake = _FakeObs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    url = ic._attach_save(OWNER, REPO, 85, "b.png", b"x")
    atts = ic._attach_list(OWNER, REPO, 85)
    save_path = url.split("?", 1)[0]
    list_path = atts[0]["url"].split("?", 1)[0]
    assert save_path == list_path
    assert save_path.endswith(ic._attach_obs_key(OWNER, REPO, 85, "b.png"))


def test_rewrite_pending_platform_url_to_archive(monkeypatch, tmp_path):
    _patch_local(monkeypatch, tmp_path)
    body = (f"正文\n\n## 附件\n[a.txt]({BASE}/static/issue_attachments/"
            f"{OWNER}/{REPO}/pending/abc.txt)")
    out = ic.rewrite_pending_attachment_urls(body, OWNER, REPO, 85)
    assert "/pending/" not in out
    assert _local_url(85, "abc.txt") in out


def test_rewrite_pending_obs_signed_url_to_archive(monkeypatch):
    fake = _FakeObs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    pending_key = ic._attach_obs_key(OWNER, REPO, "pending", "abc.png")
    signed = f"https://obs.example/{pending_key}?Signature=xxx"
    out = ic.rewrite_pending_attachment_urls(signed, OWNER, REPO, 85)
    assert "/pending/" not in out
    assert out.split("?", 1)[0].endswith(ic._attach_obs_key(OWNER, REPO, 85, "abc.png"))


def test_rewrite_keeps_other_repo_links(monkeypatch, tmp_path):
    _patch_local(monkeypatch, tmp_path)
    other = (f"{BASE}/static/issue_attachments/other/repo/pending/abc.txt")
    assert ic.rewrite_pending_attachment_urls(other, OWNER, REPO, 85) == other


def test_resolve_pending_redirect_local(monkeypatch, tmp_path):
    _patch_local(monkeypatch, tmp_path)
    ic._attach_save(OWNER, REPO, 85, "legacy.txt", b"data")
    target = ic.resolve_pending_attachment_redirect(OWNER, REPO, "legacy.txt")
    assert target == _local_url(85, "legacy.txt")
    assert ic.resolve_pending_attachment_redirect(OWNER, REPO, "missing.txt") is None


def test_pending_redirect_cache_overflow_evicts_oldest_half(monkeypatch):
    cache = {}
    monkeypatch.setattr(ic, "_PENDING_REDIRECT_CACHE", cache)
    for i in range(ic._PENDING_REDIRECT_CACHE_MAX + 1):
        ic._pending_redirect_cache_put(f"o/r/f{i}", "https://grape.test/a")
        assert len(cache) <= ic._PENDING_REDIRECT_CACHE_MAX
    assert len(cache) == (ic._PENDING_REDIRECT_CACHE_MAX + 1) - \
        (ic._PENDING_REDIRECT_CACHE_MAX + 1) // 2
    assert f"o/r/f{ic._PENDING_REDIRECT_CACHE_MAX}" in cache
    assert "o/r/f0" not in cache


def test_static_pending_request_returns_302(monkeypatch, tmp_path):
    target = "https://grape.test/static/issue_attachments/%s/%s/85/x.txt" % (OWNER, REPO)
    monkeypatch.setattr(ic, "resolve_pending_attachment_redirect",
                        lambda owner, repo, filename: target)
    app = sc.IssueAttachmentStaticFiles(directory=str(tmp_path))
    resp = asyncio.run(app.get_response(
        f"{OWNER}/{REPO}/pending/x.txt", {"type": "http", "method": "GET"}))
    assert resp.status_code == 302
    assert resp.headers["location"] == target


def test_repair_issue_pending_links_rewrites_vcs_body(monkeypatch):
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
    assert ic.repair_issue_pending_attachment_links(
        "gitcode:%s/%s" % (OWNER, REPO), OWNER, REPO, 85) is False


def test_repair_retries_after_transient_failure(monkeypatch, tmp_path):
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
    import src.domains.runtime.vcs.api_client as vac
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue

    _patch_local(monkeypatch, tmp_path)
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
    import inspect
    import src.domains.runtime.vcs.api_client as vac
    params = list(inspect.signature(vac.VcsApiClient.update_issue_body).parameters)
    assert params == ["self", "issue_number", "body", "title", "timeout"], params

def test_real_client_update_issue_body_accepts_title_kw(monkeypatch):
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
