import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


from src.domains.runtime.im import handler_async as H
from src.kernel.session_manager import db, db_lock
from tests.mgmt.test_feishu_navigation_commands import (
    _card_text,
    _clean,
    _run_msg,
    _seed,
)


def _bound(chat_id="nav_chat"):
    with db_lock:
        row = db.cursor().execute(
            "SELECT repo_key FROM repo_im_group_binding WHERE im_chat_id=?",
            (chat_id,)).fetchone()
    return row[0] if row else None



def test_allowed_only_when_repo_in_managed_list(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos",
                        lambda uid, *a, **k: [{"repo_key": "gitcode:navuser/repo-b"}])
    assert H._bind_target_allowed(1, "gitcode:navuser/repo-b") is True
    assert H._bind_target_allowed(1, "navuser/repo-b") is True
    assert H._bind_target_allowed(1, "gitcode:navuser/repo-zzz") is False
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



def test_nonexistent_repo_rejected_keeps_old_binding():
    _seed()
    try:
        assert _bound() == "gitcode:navuser/repo-a"
        api = _run_msg("绑定 acme-typo/repo")
        text = _card_text(api)
        assert "无法绑定" in text and "acme-typo/repo" in text
        assert "绑定成功" not in text
        assert _bound() == "gitcode:navuser/repo-a"
    finally:
        _clean()


def test_managed_repo_still_binds():
    _seed()
    try:
        api = _run_msg("绑定到 navuser/repo-b")
        assert "已绑定" in _card_text(api)
        assert _bound() == "gitcode:navuser/repo-b"
    finally:
        _clean()
