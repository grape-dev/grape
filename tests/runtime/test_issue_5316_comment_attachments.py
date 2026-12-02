"""Issue #5316 单测：Issue 评论中的非媒体 user-attachments 附件转存与任务注入。

覆盖 Spec 验收面：
- 链接解析：files/assets 形态、query、去重保序、非法/非本域跳过
- 转存关联：file_key + comment_id 生成确定性文件名，落盘并关联 issue/评论
- 幂等去重：同一评论重复拉取命中已有附件，不重复下载/不重复落盘
- 任务装配注入：评论附件段列出读取 URL，且不与正文附件清单重复
- 失败回执：401/410/超时/保存失败显式列出原因 + 平台代理只读临时地址
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.domains.runtime.issues_center import (
    parse_comment_attachment_links,
    _comment_attachment_filename,
    _comment_attachment_ext,
    _collect_issue_comment_file_attachments,
)

MD = "https://gitcode.com/user-attachments/files/11461441/spec.md"
ZIP = "https://gitcode.com/user-attachments/files/11461441/patch.zip"
ASSET = "https://gitcode.com/user-attachments/assets/10691287/572e09d2/notes.md"
QUERY = "https://gitcode.com/user-attachments/files/11461441/spec.md?download=1"
MEDIA = "https://gitcode.com/user-attachments/files/10691287/clip.mp4"


# ---------- 链接解析 ----------

def test_parse_files_form():
    links = parse_comment_attachment_links(f"请见附件 {MD}")
    assert links == [{
        "url": MD, "file_key": "11461441",
        "original_name": "spec.md", "source_kind": "files",
    }]


def test_parse_assets_form_and_query():
    links = parse_comment_attachment_links(f"<a href=\"{ASSET}\">notes.md</a> {QUERY}")
    assert links[0]["file_key"] == "10691287-572e09d2"
    assert links[0]["original_name"] == "notes.md"
    assert links[1]["url"] == QUERY
    assert links[1]["file_key"] == "11461441"


def test_parse_dedup_keeps_order():
    links = parse_comment_attachment_links(f"{MD} {ZIP} {MD}")
    assert [x["url"] for x in links] == [MD, ZIP]


def test_parse_ignores_foreign_and_malformed():
    assert parse_comment_attachment_links(
        "https://example.com/user-attachments/files/1/x.md "
        "https://gitcode.com/user-attachments/foo") == []
    assert parse_comment_attachment_links(None) == []
    assert parse_comment_attachment_links("") == []


# ---------- 扩展名 / 文件名 ----------

def test_comment_attachment_ext_whitelist():
    assert _comment_attachment_ext("spec.md") == ".md"
    assert _comment_attachment_ext("a.pdf") == ".pdf"
    assert _comment_attachment_ext("page.html") == ""      # 评论者可控 HTML 不落公开目录
    assert _comment_attachment_ext("weird.exe") == ""
    assert _comment_attachment_ext("noext", "text/markdown") == ".md"


def test_comment_attachment_filename_is_deterministic_and_associated():
    n1 = _comment_attachment_filename("206239385", "11461441", "spec.md", ".md")
    n2 = _comment_attachment_filename("206239385", "11461441", "spec.md", ".md")
    assert n1 == n2
    assert n1.startswith("user-comment-attachment-206239385-11461441-")
    assert n1.endswith(".md")


# ---------- 转存编排 ----------

def _patch_collect(monkeypatch, token="tk-fake", downloads=None, existing=None,
                   raise_save=False):
    import src.domains.runtime.issues_center as ic

    monkeypatch.setattr("src.domains.mgmt.public.get_gitcode_token",
                        lambda repo_key="": token, raising=False)
    calls = {"download": 0}

    class _FakeClient:
        def download_user_attachment_file(self, url, **kw):
            calls["download"] += 1
            return (downloads or {}).get(url, {"error": "HTTP 401"})

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key, token="": _FakeClient())
    monkeypatch.setattr(ic, "_attach_list", lambda o, r, n: existing or [])

    saved = []

    def fake_save(owner, repo, issue_number, filename, content):
        if raise_save:
            raise RuntimeError("obs down")
        saved.append((filename, content))
        return f"http://srv/static/issue_attachments/{owner}/{repo}/{issue_number}/{filename}"

    monkeypatch.setattr(ic, "_attach_save", fake_save)
    return calls, saved


def test_collect_transfers_and_associates(monkeypatch):
    calls, saved = _patch_collect(monkeypatch, downloads={
        MD: {"content": b"# spec", "content_type": "text/markdown", "size": 6},
    })
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 206239385, "body": f"见文档 {MD}"}])
    assert r["failed"] == []
    assert len(r["ok"]) == 1 and calls["download"] == 1
    item = r["ok"][0]
    assert item["comment_id"] == "206239385"
    assert item["filename"].startswith("user-comment-attachment-206239385-11461441-")
    assert item["url"].endswith(item["filename"])
    assert saved == [(item["filename"], b"# spec")]


def test_collect_idempotent_reuses_existing(monkeypatch):
    fname = _comment_attachment_filename("206239385", "11461441", "spec.md", ".md")
    existing = [{"filename": fname, "url": "http://srv/existing.md", "size": 6,
                 "is_image": False}]
    calls, saved = _patch_collect(monkeypatch, existing=existing)
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 206239385, "body": f"见 {MD}"}])
    assert r["ok"][0]["reused"] is True
    assert r["ok"][0]["url"] == "http://srv/existing.md"
    assert calls["download"] == 0
    assert saved == []


def test_collect_media_left_to_media_pipeline(monkeypatch):
    calls, _ = _patch_collect(monkeypatch)
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 1, "body": f"视频 {MEDIA}"}])
    assert r == {"ok": [], "failed": []}
    assert calls["download"] == 0


def test_collect_unsupported_type_receipt(monkeypatch):
    html = "https://gitcode.com/user-attachments/files/1/page.html"
    _patch_collect(monkeypatch)
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 7, "body": html}])
    assert r["ok"] == []
    assert r["failed"][0]["reason"] == "unsupported file type"
    assert "/comment-attachments/proxy?url=" in r["failed"][0]["proxy_url"]


def test_collect_http_errors_produce_explicit_receipt(monkeypatch):
    for code in ("HTTP 401", "HTTP 410", "timeout"):
        import src.domains.runtime.issues_center as ic
        ic._COMMENT_ATTACHMENT_ALLOWED_EXTS  # module import sanity
        _patch_collect(monkeypatch, downloads={MD: {"error": code}})
        r = _collect_issue_comment_file_attachments(
            "grape-dev", "grape", 5316, [{"id": 9, "body": MD}])
        assert r["ok"] == []
        assert r["failed"][0]["reason"] == code
        assert r["failed"][0]["comment_id"] == "9"
        assert "/comment-attachments/proxy?url=" in r["failed"][0]["proxy_url"]


def test_collect_save_failure_receipt(monkeypatch):
    _patch_collect(monkeypatch, raise_save=True, downloads={
        MD: {"content": b"x", "content_type": "text/markdown", "size": 1}})
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 3, "body": MD}])
    assert r["ok"] == []
    assert "save failed" in r["failed"][0]["reason"]
    assert r["failed"][0]["proxy_url"]


def test_collect_no_token_receipt(monkeypatch):
    _patch_collect(monkeypatch, token="")
    r = _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 4, "body": MD}])
    assert r["failed"][0]["reason"] == "no repo token"


def test_collect_no_links_noop(monkeypatch):
    _patch_collect(monkeypatch)
    assert _collect_issue_comment_file_attachments(
        "grape-dev", "grape", 5316, [{"id": 5, "body": "纯文本评论"}]) == {"ok": [], "failed": []}


# ---------- 任务装配注入 ----------

def test_injection_lists_read_urls_and_receipts(monkeypatch):
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr(
        "src.api.issues_center._collect_issue_comment_files_all",
        lambda *a, **k: {
            "ok": [{"filename": "user-comment-attachment-206239385-11461441-spec.md",
                    "url": "http://srv/spec.md", "comment_id": "206239385", "kind": "file"}],
            "failed": [{"url": ZIP, "comment_id": "206239385", "reason": "HTTP 401",
                        "proxy_url": "http://srv/proxy?url=zip"}],
        }, raising=False)
    pb._COMMENT_FILE_CACHE.clear()
    out = pb._collect_comment_files_for_injection(
        "gitcode:grape-dev/grape", "grape-dev", "grape", "5316", "coding")
    assert "## Comment File Attachments" in out
    assert "206239385" in out and "http://srv/spec.md" in out
    assert "HTTP 401" in out and "http://srv/proxy?url=zip" in out


def test_injection_filters_auto_comment_files_from_generic_list(monkeypatch):
    import src.kernel.prompt_builder as pb
    auto = "user-comment-attachment-1-2-spec.md"
    normal = "manual.txt"
    monkeypatch.setattr("src.api.issues_center._attach_list",
                        lambda o, r, n: [
                            {"filename": auto, "url": "http://srv/auto.md", "is_image": False},
                            {"filename": normal, "url": "http://srv/manual.txt", "is_image": False},
                        ], raising=False)
    monkeypatch.setattr("src.api.issues_center._collect_issue_user_images",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr("src.api.issues_center._collect_issue_media_attachments",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr(pb, "_collect_comment_files_for_injection",
                        lambda *a, **k: "\n## Comment File Attachments (test)\n- auto\n")
    parts = []
    pb._inject_attachments_by_role(parts, "gitcode:grape-dev/grape", "#5316", "coding")
    out = "\n".join(parts)
    generic = out.split("## Comment File Attachments", 1)[0]
    assert normal in generic
    assert auto not in generic