from __future__ import annotations

import os

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.db_setup import init_database

init_database()

from src.kernel.prompt_builder import build_devops_agent_prompt

REPO = "gitcode:6214a/repo"
ISSUE_NUM = 96214


def test_prompt_builder_tolerates_missing_payload():
    evt = {
        "type": "a2a_event",
        "repository": "owner/repo",
        "repo_key": REPO,
        "issue_id": f"#{ISSUE_NUM}",
        "_a2a_context": "上一位 Agent 的处理摘要",
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["s"], agent_type="coding")
    assert prompt
    assert "## Event Payload Missing" in prompt
