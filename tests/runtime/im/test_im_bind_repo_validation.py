"""自然语言「绑定 owner/repo」入口校验（Issue: 不存在的仓库也回"绑定成功"）。

现象：飞书里发「绑定 acme-typo/repo」→ 落库 gitcode:acme-typo/repo + 回「✅ 绑定成功」，
该仓库在平台里根本不存在。校验口径 = 与 `/repo` 列表同源的 get_managed_repos。
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest  # noqa: E402

from tests.mgmt.test_feishu_navigation_commands import (  # noqa: E402
    _card_text, _clean, _run_msg, _seed,
)
from src.domains.runtime.im import handler_async as H  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402


def _bound(chat_id="nav_chat"):
    with db_lock:
        row = db.cursor().execute(
            "SELECT repo_key FROM repo_im_group_binding WHERE im_chat_id=?",
            (chat_id,)).fetchone()
    return row[0] if row else None


# ---- 单元：校验函数本身 ----

def test_allowed_only_when_repo_in_managed_list(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos",
                        lambda uid, *a, **k: [{"repo_key": "gitcode:navuser/repo-b"}])
    assert H._bind_target_allowed(1, "gitcode:navuser/repo-b") is True
    # 裸名也要能对上（调用方可能还没带前缀）
    assert H._bind_target_allowed(1, "navuser/repo-b") is True
    assert H._bind_target_allowed(1, "gitcode:navuser/repo-zzz") is False
    # 拿不到用户 → 不放行
    assert H._bind_target_allowed(0, "gitcode:navuser/repo-b") is False


def test_fail_closed_when_lookup_raises(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("mgmt db unavailable")

    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos", _boom)
    assert H._bind_target_allowed(1, "gitcode:navuser/repo-a") is False


def test_rejected_card_tells_where_to_go():
    card = H._bind_rejected_card("gitcode:acme-typo/repo")
    body = " ".join(getattr(b, "text", "") or "" for b in card.blocks)
    assert "无法绑定" in body and "acme-typo/repo" in body
    assert "/repo" in body


# ---- 行为：走真 process_chat_async ----

def test_nonexistent_repo_rejected_keeps_old_binding():
    """拼错的仓库名：不回"绑定成功"、不落库、原绑定保持不变。"""
    _seed()
    try:
        assert _bound() == "gitcode:navuser/repo-a"
        api = _run_msg("绑定 acme-typo/repo")
        text = _card_text(api)
        assert "无法绑定" in text and "acme-typo/repo" in text
        assert "绑定成功" not in text
        assert _bound() == "gitcode:navuser/repo-a"   # 旧绑定未被覆盖
    finally:
        _clean()


def test_managed_repo_still_binds():
    """白名单内的仓库照旧绑定成功。"""
    _seed()
    try:
        api = _run_msg("绑定到 navuser/repo-b")
        assert "已绑定" in _card_text(api)
        assert _bound() == "gitcode:navuser/repo-b"
    finally:
        _clean()