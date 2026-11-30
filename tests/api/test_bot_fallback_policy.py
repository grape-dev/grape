"""平台 bot PAT 回落的可关闭开关（S-3 剩余边界）。"""

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as api


def test_bot_fallback_enabled_by_default(monkeypatch):
    monkeypatch.delenv("GRAPE_PLATFORM_BOT_FALLBACK", raising=False)
    assert api._bot_fallback_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "off", "no", "FALSE"])
def test_bot_fallback_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv("GRAPE_PLATFORM_BOT_FALLBACK", value)
    assert api._bot_fallback_enabled() is False


def test_platform_task_fails_closed_when_disabled(monkeypatch):
    monkeypatch.setenv("GRAPE_PLATFORM_BOT_FALLBACK", "0")
    user = {"auth_type": "session_token", "id": "0", "agent_type": "coding",
            "repo_key": "gitcode:acme/demo"}
    with pytest.raises(HTTPException) as e:
        api._repo_token("acme", "demo", user, "gitcode")
    assert e.value.status_code == 424
    assert e.value.detail["error_code"] == "PLATFORM_BOT_FALLBACK_DISABLED"