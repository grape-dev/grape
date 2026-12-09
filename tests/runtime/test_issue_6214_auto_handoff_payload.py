# -*- coding: utf-8 -*-
"""Issue #6214 回归：无 payload 的 devops 合成事件下 prompt 构建的缺键容错。

``build_devops_agent_prompt`` 需容忍 devops 类合成事件（A2A 交办、队列补派等）
不带 ``payload`` 键或 payload 非 dict 的情况：本用例验证此时不抛
``KeyError('payload')`` / ``AttributeError``，显式标注「Event Payload Missing」
后继续构建，prompt 不为空。

跑法：``python3 -m pytest -q tests/runtime/test_issue_6214_auto_handoff_payload.py``
"""
from __future__ import annotations

import os

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.db_setup import init_database

init_database()

from src.kernel.prompt_builder import build_devops_agent_prompt

REPO = "gitcode:6214a/repo"
ISSUE_NUM = 96214


def test_prompt_builder_tolerates_missing_payload():
    """无 payload 的合成事件不再抛 ``KeyError('payload')``，显式标注缺失后继续构建。"""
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
