"""Batch acceptance 2026-11-16 (evening increment): impact surface.

Covers the kept groups (#2429 / #2555 / #2514 / #2649). #2693/#2692/#2717 were reverted.
Two groups (#2693 / #2692) were reverted this round and are not exercised here.

Run: cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_20261116b_impact.py
"""
from __future__ import annotations

import os
import re
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)


# ---------------------------------------------------------------- shared judges
def test_impact_qa_judge_single_source_feeds_every_entry():
    """#2429: one verdict function feeds merge gate + 4 issues_center call sites."""
    src = open(os.path.join(ROOT, "src/api/qa_gate.py"), encoding="utf-8").read()
    # 结论只由 _classify_qa_text 一处产出（其余入口都是它的包装）
    assert src.count("_classify_qa_text(_blob)") == 1
    api = open(os.path.join(ROOT, "src/api/git_repo_api.py"), encoding="utf-8").read()
    center = open(os.path.join(ROOT, "src/api/issues_center.py"), encoding="utf-8").read()
    assert api.count("collect_qa_failures(") >= 2          # merge gate + issue close path
    assert center.count("gate_or_annotate(") >= 4          # 收单 / 审核 4 处


def test_impact_a2a_skip_contract_fields_on_every_helper():
    """#2555 + #2717: every skip exit must carry the contract fields."""
    from src.domains.runtime.routes import webhook as w
    for skipped in ("duplicate_a2a", "repo_mismatch", "not_in_scene", "task_cancelled"):
        body = w._a2a_skip_response(skipped, agent="coding", source_seq=3).body.decode()
        for field in ('"ok":false', '"skipped"', '"reason"', '"detail"',
                      '"handoff_result"', '"source_seq":3'):
            assert field in body, (skipped, field)


def test_impact_contract_schema_declares_new_skip_fields():
    schema = open(os.path.join(ROOT, "contracts/a2a_handoff_response.schema.json"),
                  encoding="utf-8").read()
    for field in ("skipped", "reason", "detail", "handoff_result", "source_seq"):
        assert field in schema, field


# ------------------------------------------------------- defaults / semantics
def test_impact_workspace_strict_defaults_on():
    from src.domains.runtime.engine import repogit
    saved = os.environ.pop("GRAPE_WORKSPACE_STRICT", None)
    try:
        assert repogit._workspace_strict() is True          # 未配置 = 默认开
        assert repogit._workspace_strict("0") is False      # 显式关闭
    finally:
        if saved is not None:
            os.environ["GRAPE_WORKSPACE_STRICT"] = saved


def test_impact_board_banner_keys_exist_and_cache_bumped():
    zh = open(os.path.join(ROOT, "src/api/static/locales/zh/tasks.json"), encoding="utf-8").read()
    en = open(os.path.join(ROOT, "src/api/static/locales/en/tasks.json"), encoding="utf-8").read()
    for pack in (zh, en):
        assert "refresh_failed_keep" in pack and "board" in pack
    html = open(os.path.join(ROOT, "src/api/static/index.html"), encoding="utf-8").read()
    ver = int(re.search(r"__I18N_CACHE_VER__='(\d+)'", html).group(1))
    assert ver >= 46, f"i18n cache version must be bumped for the new banner keys, got {ver}"
    assert re.search(r"pages/issues\.js\?v=(\d+)", html).group(1) >= "147"


def test_impact_board_frame_key_covers_every_data_dimension():
    """#2649: frame identity must carry each dimension that changes the data subset."""
    js = open(os.path.join(ROOT, "src/api/static/js/pages/issues.js"), encoding="utf-8").read()
    body = js[js.index("function _boardFrameKey()"): js.index("// Issue #2649：按 id 跨列聚合")]
    for dim in ("repoKey", "_tasksViewMode", "_tasksMode", "_tasksSortOrder",
                "_taskQuery", "_taskFilterStatuses", "_taskFilterAssignees"):
        assert dim in body, dim


# ------------------------------------------------ cross-feature intersections
def test_impact_reverted_groups_leave_no_orphan_symbols():
    """#2693 / #2692 reverted: no dangling imports for the removed helpers."""
    import subprocess
    for symbol in ("analyze_write_targets", "resolve_write_targets", "CommandPathParseError",
                   "_derive_scene_handoff", "audit_tool_use_event"):
        out = subprocess.run(["grep", "-rl", symbol, os.path.join(ROOT, "src")],
                             capture_output=True, text=True).stdout.strip()
        assert out == "", f"{symbol} still referenced in {out}"