import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"),
)

import pytest


def test_chat_message_keeps_plugins_field():
    from src.domains.runtime.routes.chat import ChatMessage

    msg = ChatMessage(message="hi", repo_key="gitcode:o/r", plugins=["demo", "other"])
    assert msg.plugins == ["demo", "other"]


def test_general_chat_prompt_injects_selected_plugins(monkeypatch):
    from src.domains.runtime.engine import plugin_state
    from src.kernel.prompt_builder import build_general_chat_prompt

    monkeypatch.setattr(
        plugin_state,
        "collect_plugin_capabilities",
        lambda *a, **k: [
            {
                "name": "demo",
                "version": "1.2.3",
                "capabilities": "示例能力",
                "hooks": ["scene_node"],
                "status": "ready",
                "health": "ok",
            }
        ],
    )

    prompt = build_general_chat_prompt(
        "use it", repo_key="gitcode:o/r", plugins=["demo"]
    )
    assert "## Plugin Capabilities" in prompt
    assert "demo" in prompt
    assert "1.2.3" in prompt


def test_general_chat_prompt_degrades_to_names_when_state_unavailable(monkeypatch):
    from src.domains.runtime.engine import plugin_state
    from src.kernel.prompt_builder import build_general_chat_prompt

    def _boom(*a, **k):
        raise RuntimeError("state unavailable")

    monkeypatch.setattr(plugin_state, "collect_plugin_capabilities", _boom)

    prompt = build_general_chat_prompt(
        "use it", repo_key="gitcode:o/r", plugins=["demo"]
    )
    assert "## Plugin Capabilities" in prompt
    assert "demo" in prompt


def test_issue_chat_prompt_injects_selected_plugins(monkeypatch):
    from src.domains.runtime.engine import plugin_state
    from src.kernel.prompt_builder import build_issue_chat_prompt

    monkeypatch.setattr(plugin_state, "collect_plugin_capabilities", lambda *a, **k: [])

    prompt = build_issue_chat_prompt(
        "use it",
        "gitcode:o/r",
        [],
        {"conv_type": "task", "issue_number": 1, "title": "t"},
        plugins=["demo"],
    )
    assert "## Plugin Capabilities" in prompt
    assert "demo" in prompt


def test_runtime_detail_exposes_desired_plugins(monkeypatch):
    from src.domains.mgmt.plugins import resolver
    from src.domains.mgmt.routes import settings

    monkeypatch.setattr(resolver, "desired_plugins_for_tags", lambda tags: ["seed-a"])
    out = settings._runtime_desired_plugins({"id": 999999999, "agent_tags": ["coding"]})
    assert "seed-a" in out


def test_chat_prompt_forwards_plugins():
    from src.domains.runtime.routes.chat import _build_chat_prompt_for

    prompt, _ = _build_chat_prompt_for(
        {"runtime_id": 0},
        {"id": "1", "username": "u"},
        {},
        [],
        "gitcode:o/r",
        {"conv_type": "chat"},
        "hi",
        "chat",
        0,
        plugins=["demo"],
    )
    assert "## Plugin Capabilities" in prompt
