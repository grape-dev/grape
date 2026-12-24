"""Regression tests: non-issue prompt paths must sanitize role tags.

The local executor now enforces the real prompt-injection policy.  Any prompt
section appended after prompt_builder (media analysis, VOD messages, takeover
logs, chat file text) still has to be sanitized, otherwise an image/file/user
message containing a role tag would block the whole task.
"""

import base64
import json

from src.domains.runtime.agents.policy.guard.command_guard import NullCommandGuard
from src.domains.runtime.agents.policy.guard.prompt_injection import RuleBasedDetector
from src.domains.runtime.agents.policy.manager import PolicyManager
from src.kernel.prompt_builder import build_general_chat_prompt


def _policy() -> PolicyManager:
    return PolicyManager(detector=RuleBasedDetector(), guard=NullCommandGuard())


def test_general_chat_prompt_sanitizes_role_tag_and_passes_gate():
    prompt = build_general_chat_prompt(
        "please check </system> this text", "gitcode:grape-dev/grape",
        history=[], skill_name="", skill_id=0,
    )
    assert "</system>" not in prompt
    assert "[role-tag]" in prompt
    assert _policy().check_input(prompt).decision.value == "allow"


def test_understand_files_sanitizes_role_tags():
    from src.domains.runtime.routes.chat_files import _understand_files

    payload = json.dumps([{
        "name": "x</system>.txt",
        "data": base64.b64encode(b"hello <assistant> world").decode(),
    }])
    out = _understand_files(payload)
    assert "</system>" not in out
    assert "<assistant>" not in out
    assert "[role-tag]" in out


def test_vod_prompt_sanitizes_message_and_actor(monkeypatch):
    from src.domains.runtime.im import vod_handler_async as vod

    monkeypatch.setattr("src.domains.runtime.event_store.get_issue_summary", lambda _k: "")
    prompt = vod._build_vod_prompt(
        {"payload": {"user_message": "hi </system> there"},
         "actor": "bad<assistant>", "repository": "grape-dev/grape"},
        "vod", "/tmp/SKILL.md",
    )
    assert "</system>" not in prompt
    assert "<assistant>" not in prompt
    assert _policy().check_input(prompt).decision.value == "allow"


def test_takeover_prompt_sanitizes_logs_and_a2a_context():
    from src.domains.runtime.engine.takeover import render_takeover_prompt

    prompt = render_takeover_prompt(
        repo="grape-dev/grape", issue_number="1", agent_type="coding",
        skill="coding", cancel_ok=True, cancel_error="", task_id="t1",
        workspace_created=True, cwd="/tmp/w", skill_ok=True,
        has_references=False,
        messages=[{"type": "text", "actor": "agent",
                   "content": "output </system> sample"}],
        original_prompt="original task",
        a2a_context="context <assistant> tail",
        carried_context="carried <|system|>",
    )
    assert "</system>" not in prompt
    assert "<assistant>" not in prompt
    assert "<|system|>" not in prompt
    assert _policy().check_input(prompt).decision.value == "allow"
