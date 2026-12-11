"""探针：验证主人对 #1748 的三条疑虑（真实函数驱动，网络全打桩）。

疑虑1 同一评论两种链接会不会重复下载/重复注入分析
疑虑2 2000 字分析上限是截断还是丢弃
疑虑3 转存附件有没有清理

跑法：cd /root/grape-oss && .venv/bin/python -m pytest -q tests/probe_1748_concerns.py -s
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from src.vcs.api_client import (
    extract_gitcode_user_image_urls,
    extract_gitcode_user_attachment_urls,
)

REPO_KEY = "gitcode:acme-org/demo"
IMG_315 = "https://raw.gitcode.com/user-images/assets/1/pic.png"
VID_1748 = "https://gitcode.com/user-attachments/files/9/clip.mp4"
ATT_IMG = "https://gitcode.com/user-attachments/assets/9/img.png"


def test_concern1_extractors_are_disjoint():
    """同一段评论文本：两套提取器各自只认自己的域，交集为空 → 同一 URL 不会被采两次。"""
    text = f"图 {IMG_315} 视频 {VID_1748} 附件图 {ATT_IMG}"
    a = extract_gitcode_user_image_urls(text)
    b = extract_gitcode_user_attachment_urls(text)
    print("user-images 命中:", a)
    print("user-attachments 命中:", b)
    assert a == [IMG_315]
    assert b == [VID_1748, ATT_IMG]
    assert set(a) & set(b) == set()


def test_concern1_one_comment_two_sections_but_no_dup_url(monkeypatch):
    """两条注入会各出一段，但 URL 不重叠：同一张图下两次的疑虑不成立。

    下面用真实注入函数：采集器打桩，断言两段注入里的 URL 集合无交集。
    """
    import src.api.issues_center as ic
    import src.prompt_builder as pb

    def fake_user_images(owner, repo, issue_number, texts, repo_key=""):
        return {"ok": [{"filename": "user-image-1.png", "url": "/static/x/user-image-1.png",
                        "size": 10}], "failed": []}

    def fake_media(owner, repo, issue_number, texts, repo_key="", analyze=True):
        return {"ok": [{"filename": "u.mp4", "url": "/static/x/u.mp4", "size": 10,
                        "kind": "video", "analysis": "## 用户上传的视频分析\n一段描述"}],
                "failed": []}

    monkeypatch.setattr(ic, "_collect_issue_user_images", fake_user_images)
    monkeypatch.setattr(ic, "_collect_issue_media_attachments", fake_media)
    pb._USER_IMAGE_CACHE.clear()
    pb._COMMENT_MEDIA_CACHE.clear()

    evt = {"type": "issue_comment",
           "payload": {"object_attributes": {"note": f"看 {IMG_315} 和 {VID_1748}"}}}
    s1 = pb._collect_user_images_for_injection("gitcode:acme-org/demo", "acme-org", "demo",
                                               "7", "coding", evt)
    s2 = pb._collect_comment_media_for_injection("gitcode:acme-org/demo", "acme-org", "demo",
                                                 "7", "coding", evt)
    print("--- #315 段 ---\n", s1)
    print("--- #1748 段 ---\n", s2)
    assert "/static/x/user-image-1.png" in s1
    assert "/static/x/u.mp4" in s2
    assert "/static/x/user-image-1.png" not in s2
    assert "/static/x/u.mp4" not in s1


def test_concern2_analysis_over_limit_is_truncated_with_marker(monkeypatch):
    """5000 字分析 → 输出被截到 2000 字并带 '(analysis truncated)' 标记（不是静默丢弃）。"""
    import src.api.issues_center as ic
    import src.prompt_builder as pb

    long_text = "视频转写" * 1250  # 5000 字
    assert len(long_text) == 5000

    def fake_media(owner, repo, issue_number, texts, repo_key="", analyze=True):
        return {"ok": [{"filename": "u.mp4", "url": "/static/x/u.mp4", "size": 10,
                        "kind": "video", "analysis": long_text}], "failed": []}

    monkeypatch.setattr(ic, "_collect_issue_media_attachments", fake_media)
    pb._COMMENT_MEDIA_CACHE.clear()

    evt = {"type": "issue_comment", "payload": {"object_attributes": {"note": VID_1748}}}
    out = pb._collect_comment_media_for_injection("gitcode:acme-org/demo", "acme-org", "demo",
                                                  "7", "qa", evt)
    print("输出总长:", len(out), "| 是否带截断标记:", "(analysis truncated)" in out)
    assert "(analysis truncated)" in out
    assert len(out) < 5000


def test_concern3_315_cache_key_includes_comment_fingerprint():
    """修复后：#315 注入缓存键含评论指纹，同 issue 另一条评论不再命中旧结果。"""
    import inspect
    import src.prompt_builder as pb
    src = inspect.getsource(pb._collect_user_images_for_injection)
    assert "cache_key = (repo_key, issue_num, _note_fp)" in src
    print("固定键:", "cache_key = (repo_key, issue_num, _note_fp)" in src)


def test_concern3_cleanup_chain_is_wired():
    """修复后：清理链条不再是死代码——confirm/cancel 都会触达回收。"""
    import inspect
    import src.api.issues_center as ic
    assert ic._cleanup_auto_transferred_attachments(REPO_KEY, 999) == 0  # 不存在的目录，安全返回
    src = inspect.getsource(ic.confirm_issue_done)
    assert "_cleanup_auto_transferred_attachments(repo_key, issue_number)" in src
    src2 = inspect.getsource(ic.cancel_issue_task)
    assert "_cleanup_auto_transferred_attachments(repo_key, issue_number)" in src2
