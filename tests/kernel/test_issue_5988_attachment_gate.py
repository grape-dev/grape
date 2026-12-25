"""Issue #5988：Issue 事件提示「User Attachments」附件段按附件清单/attachments_count 门控。

覆盖：
- attachments_count=0（附件清单为空）：不渲染「## User Attachments」段，也不下发图片分析/转述指令
- attachments_count>0：附件段与图片分析指令保持原样（回归保护）
- issue_opened / a2a_event / issue_comment（澄清续办）等全部 Issue 事件入口统一门控
"""
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import src.kernel.prompt_builder as pb


def _make_evt(evt_type="issue_opened"):
    return {
        "type": evt_type,
        "source": "gitcode",
        "repository": "grape-dev/grape",
        "repo_key": "gitcode:grape-dev/grape",
        "issue_id": "#5988",
        "payload": {
            "issue": {"number": 5988, "title": "t", "body": "纯文本正文，无附件"},
            "object_attributes": {},
        },
        "_a2a_context": "前序摘要",
        "actor": "tester",
    }


def _patch(monkeypatch, attachments):
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda *a, **k: list(attachments), raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_user_images",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_media_attachments",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr(pb, "_collect_comment_files_for_injection",
                        lambda *a, **k: "", raising=False)
    pb._USER_IMAGE_CACHE.clear()
    pb._COMMENT_MEDIA_CACHE.clear()
    pb._COMMENT_FILE_CACHE.clear()


def _inject(monkeypatch, agent_type, attachments, evt_type="issue_opened"):
    _patch(monkeypatch, attachments)
    parts = []
    pb._inject_attachments_by_role(parts, "gitcode:grape-dev/grape", "#5988",
                                   agent_type, 0, evt=_make_evt(evt_type))
    return "\n".join(parts)


IMAGE = {"filename": "screenshot.png", "url": "http://srv/screenshot.png", "is_image": True}
FILE = {"filename": "spec.md", "url": "http://srv/spec.md", "is_image": False}


# ---------- 0：无附件不渲染附件段、不下发图片指令 ----------

@pytest.mark.parametrize("agent_type", ["vod", "issue", "coding"])
def test_no_attachments_omits_attachment_section(monkeypatch, agent_type):
    out = _inject(monkeypatch, agent_type, [])
    assert "## User Attachments" not in out
    assert "analyze the image content" not in out
    assert "转述" not in out


@pytest.mark.parametrize("evt_type", ["issue_opened", "a2a_event", "issue_comment"])
def test_gate_covers_all_issue_event_entries(monkeypatch, evt_type):
    out = _inject(monkeypatch, "vod", [], evt_type=evt_type)
    assert "## User Attachments" not in out
    assert "analyze the image content" not in out


# ---------- >0：行为不变（回归保护） ----------

def test_vod_with_image_and_file_keeps_section(monkeypatch):
    out = _inject(monkeypatch, "vod", [IMAGE, FILE])
    assert "## User Attachments" in out
    assert "screenshot.png: http://srv/screenshot.png" in out
    assert "spec.md: http://srv/spec.md" in out
    assert "analyze the image content" in out
    assert "include the image description in the A2A handoff context" in out


def test_issue_with_attachments_keeps_section(monkeypatch):
    out = _inject(monkeypatch, "issue", [IMAGE, FILE])
    assert "## User Attachments" in out
    assert "screenshot.png" in out
    assert "spec.md" in out


def test_coding_with_file_keeps_section(monkeypatch):
    out = _inject(monkeypatch, "coding", [FILE])
    assert "## User Attachments" in out
    assert "spec.md: {{ATTACHMENTS_DIR}}/spec.md" in out
    assert "fallback signed URL: http://srv/spec.md" in out
    assert "local materialized paths" in out


# ---------- 端到端：build_devops_agent_prompt 入口同样门控 ----------

def test_build_prompt_no_attachments_no_section(monkeypatch):
    _patch(monkeypatch, [])
    prompt = pb.build_devops_agent_prompt(_make_evt("issue_opened"), [], "", ["vod"], agent_type="vod")
    assert "## User Attachments" not in prompt
    assert "analyze the image content" not in prompt


def test_build_prompt_with_attachments_keeps_section(monkeypatch):
    _patch(monkeypatch, [IMAGE])
    prompt = pb.build_devops_agent_prompt(_make_evt("issue_opened"), [], "", ["vod"], agent_type="vod")
    assert "## User Attachments" in prompt
    assert "screenshot.png: http://srv/screenshot.png" in prompt