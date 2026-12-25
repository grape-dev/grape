"""Issue #6070 回归用例：事件提示附件段按真实附件条件渲染。

覆盖分支：
- 无附件：vod/issue/coding 均不出现「## User Attachments」或图片分析引导
- _attach_list 图片附件：vod 输出附件段+数量+「- image <name>: <url>」+图片分析引导
- #315 user-images 采集（collected）：vod 输出 user image 行与图片分析引导
- 仅有文件：vod 输出文件引导且不出现图片分析引导；coding 不误报图片已分析
- issue 角色有附件：输出数量+文件名清单，图片/非图片说明按实际类型出现
- coding 仅有图片：显式提示图片已由 VOD 分析，且不注入图片 URL
- coding 文件+图片：文件下载清单 + 图片已分析说明
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

U1 = "https://raw.gitcode.com/user-images/assets/10691287/abc/image.png"


def _evt():
    return {
        "type": "issue_opened",
        "source": "gitcode",
        "repository": "grape-dev/grape",
        "repo_key": "gitcode:grape-dev/grape",
        "issue_id": "#6070",
        "payload": {
            "issue": {"number": 6070, "title": "t", "body": "纯文本正文"},
            "object_attributes": {},
        },
        "actor": "tester",
    }


def _inject(monkeypatch, agent_type, attachments=None, collected=None):
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda owner, repo, n: list(attachments or []), raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_user_images",
                        lambda owner, repo, n, texts, repo_key="": collected or {"ok": [], "failed": []},
                        raising=False)
    pb._USER_IMAGE_CACHE.clear()
    parts = []
    pb._inject_attachments_by_role(parts, "gitcode:grape-dev/grape", "#6070", agent_type, 0, evt=_evt())
    return "\n".join(parts)


def test_no_attachments_no_section_for_all_roles(monkeypatch):
    for agent_type in ("vod", "issue", "coding"):
        out = _inject(monkeypatch, agent_type)
        assert "## User Attachments" not in out
        assert "Images:" not in out
        assert "user-uploaded attachment" not in out


def test_image_attachment_vod_renders_image_line_and_count(monkeypatch):
    images = [{"filename": "pic.png", "url": "http://srv/pic.png", "is_image": True}]
    out = _inject(monkeypatch, "vod", attachments=images)
    assert "## User Attachments" in out
    assert "The Issue contains 1 user-uploaded attachment(s)" in out
    assert "- image pic.png: http://srv/pic.png" in out
    assert "Images: analyze the image content" in out


def test_user_image_collected_vod_renders_section(monkeypatch):
    collected = {"ok": [{"filename": "user-image-1.png", "url": U1, "size": 4}],
                 "failed": []}
    out = _inject(monkeypatch, "vod", collected=collected)
    assert "## User Attachments" in out
    assert "user-image-1.png: " + U1 in out
    assert "Images: analyze the image content" in out


def test_file_only_vod_does_not_render_image_guidance(monkeypatch):
    files = [{"filename": "spec.md", "url": "http://srv/spec.md", "is_image": False}]
    out = _inject(monkeypatch, "vod", attachments=files)
    assert "## User Attachments" in out
    assert "- file spec.md: http://srv/spec.md" in out
    assert "Text/code/documents" in out
    assert "Images:" not in out


def test_issue_with_attachments_lists_names_and_count(monkeypatch):
    atts = [
        {"filename": "pic.png", "url": "http://srv/pic.png", "is_image": True},
        {"filename": "spec.md", "url": "http://srv/spec.md", "is_image": False},
    ]
    out = _inject(monkeypatch, "issue", attachments=atts)
    assert "## User Attachments" in out
    assert "The user uploaded 2 attachment(s)" in out
    assert "pic.png" in out and "spec.md" in out
    assert "Image attachments have been analyzed" in out
    assert "materialized at these local paths" in out


def test_coding_image_only_notes_analyzed_without_url(monkeypatch):
    images = [{"filename": "pic.png", "url": "http://srv/pic.png", "is_image": True}]
    out = _inject(monkeypatch, "coding", attachments=images)
    assert "## User Attachments" in out
    assert "1 image attachment(s)" in out
    assert "Image attachments have been analyzed" in out
    assert "http://srv/pic.png" not in out


def test_coding_files_and_images_notes_analyzed(monkeypatch):
    atts = [
        {"filename": "spec.md", "url": "http://srv/spec.md", "is_image": False},
        {"filename": "pic.png", "url": "http://srv/pic.png", "is_image": True},
    ]
    out = _inject(monkeypatch, "coding", attachments=atts)
    assert "## User Attachments" in out
    assert "- spec.md: {{ATTACHMENTS_DIR}}/spec.md" in out
    assert "fallback signed URL: http://srv/spec.md" in out
    assert "Image attachments have been analyzed" in out


def test_file_only_coding_does_not_claim_images_analyzed(monkeypatch):
    files = [{"filename": "spec.md", "url": "http://srv/spec.md", "is_image": False}]
    out = _inject(monkeypatch, "coding", attachments=files)
    assert "## User Attachments" in out
    assert "- spec.md: {{ATTACHMENTS_DIR}}/spec.md" in out
    assert "fallback signed URL: http://srv/spec.md" in out
    assert "Image attachments have been analyzed" not in out
