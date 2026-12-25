import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def _read_handler_async() -> str:
    with open(os.path.join(ROOT, "src", "domains", "runtime", "im", "handler_async.py"), encoding="utf-8") as f:
        return f.read()


def test_user_info_queries_gitcode_nickname():
    src = _read_handler_async()
    assert "SELECT gitcode_user, feishu_name, gitcode_nickname FROM unified_user_mapping" in src


def test_user_info_injects_gitcode_nickname_line():
    src = _read_handler_async()
    assert 'GitCode 昵称: {gitcode_nickname}' in src


def test_user_info_keeps_feishu_name_line():
    src = _read_handler_async()
    assert "飞书 昵称" in src
    assert "gitcode_nickname" in src


def test_user_info_no_fallback_when_nickname_empty():
    src = _read_handler_async()
    assert "gitcode_nickname and gitcode_nickname != gitcode_login" in src
