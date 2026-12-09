"""Issue #5276：QA 门禁命令按 repo_key 解析真实脚本，缺失回退并给可探测说明。

背景：平台为 QA 场景下发的任务 prompt/被审 PR head 锚点写死 ``scripts/run-checks.sh``，
而本仓真实脚本为 ``scripts/check-all.sh``，QA 按 prompt 执行必然 ``No such file``。

覆盖三类存在性分支（仅 check-all / 仅 run-checks / 都不存在）+ prompt 锚点产出
+ 派发前探测接线。

Issue #5409 复审后门禁段收敛为单一入口（prompt_builder._resolve_review_gate_plan
→ review_gate.render_gate_section），原 ``QA_GATE_FALLBACK_SCRIPT`` /
``QA_GATE_PROBE_HINT`` / ``resolve_qa_gate_script`` 内联解析段已删除；本文件
锚定重构后语义面：探测命中 / 映射优先 / 未命中标准降级（命令置空 + 显式
未观察项 + detail 留痕），不把不存在的脚本当下发命令。
"""
from __future__ import annotations

import src.kernel.prompt_builder as pb
from src.kernel.prompt_builder import build_devops_agent_prompt
from src.kernel.review_gate import (
    SOURCE_DEGRADED,
    SOURCE_MAPPING,
    SOURCE_PROBE,
)


# ---------------------------------------------------------------- 纯解析三分支


def _probe_entry(found, commands, detail="candidate"):
    return {
        "found": found,
        "path": commands[0].split(" ", 1)[-1] if commands else "",
        "command": commands[0] if commands else "",
        "commands": list(commands),
        "detail": detail,
        "pr_commands": [],
    }


def _with_probe(monkeypatch, entry):
    monkeypatch.setattr(pb, "_probe_review_gate", lambda *a, **k: entry)


def test_resolve_prefers_check_all_when_present(monkeypatch):
    """分支一：探测命中 check-all.sh → plan 命令锚定 check-all.sh。"""
    _with_probe(monkeypatch, _probe_entry(
        True, ["bash scripts/check-all.sh"]))
    plan = pb._resolve_review_gate_plan("gitcode:owner/repo", 5276, {})
    assert plan["source"] == SOURCE_PROBE
    assert plan["commands"] == ["bash scripts/check-all.sh"]


def test_resolve_uses_run_checks_when_only_it_exists(monkeypatch):
    """分支二：仓库仅存在 run-checks.sh → 兼容识别，使用 run-checks.sh。"""
    _with_probe(monkeypatch, _probe_entry(
        True, ["bash scripts/run-checks.sh"]))
    plan = pb._resolve_review_gate_plan("gitcode:owner/repo", 5276, {})
    assert plan["source"] == SOURCE_PROBE
    assert plan["commands"] == ["bash scripts/run-checks.sh"]


def test_resolve_falls_back_to_standard_degradation_when_none_exists(monkeypatch):
    """分支三：探测未命中 → 标准降级 plan（命令置空 + 显式未观察项 + detail 留痕）。"""
    _with_probe(monkeypatch, _probe_entry(
        False, [], detail="not_found"))
    plan = pb._resolve_review_gate_plan("gitcode:owner/repo", 5276, {})
    assert plan["source"] == SOURCE_DEGRADED
    assert plan["commands"] == []
    assert plan["not_observed"]  # 显式列出未观察项，不得声称门禁通过
    assert plan["detail"] == "not_found"
    # 探测异常（probe_failed）同样走标准降级，不下发死命令
    _with_probe(monkeypatch, _probe_entry(
        False, [], detail="probe_failed: x"))
    assert pb._resolve_review_gate_plan(
        "gitcode:owner/repo", 5276, {})["source"] == SOURCE_DEGRADED


def test_resolve_mapping_takes_priority_over_probe(monkeypatch):
    """映射优先：场景 REVIEW_GATE_COMMANDS / 模板映射非空时不探测。"""
    _with_probe(monkeypatch, _probe_entry(
        True, ["bash scripts/check-all.sh"]))
    monkeypatch.setattr(
        pb, "_resolve_review_gate_mapping", lambda *a, **k: ["make lint"])
    plan = pb._resolve_review_gate_plan("gitcode:owner/repo", 5276, {})
    assert plan["source"] == SOURCE_MAPPING
    assert plan["commands"] == ["make lint"]


# ---------------------------------------------------------------- prompt 锚点


def _qa_evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": "gitcode:owner/repo",
        "issue_id": "#5276",
        "payload": {"pull_request": {"number": 5276, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }


def _qa_prompt(monkeypatch, entry):
    _with_probe(monkeypatch, entry)
    return build_devops_agent_prompt(_qa_evt(), [], "", ["qa"], agent_type="qa")


def test_prompt_uses_resolved_check_all_and_not_missing_run_checks(monkeypatch):
    """探测命中 check-all.sh 时，复跑指令锚定 check-all.sh，不把 run-checks 当门禁。"""
    prompt = _qa_prompt(monkeypatch, _probe_entry(
        True, ["bash scripts/check-all.sh"]))
    assert "门禁 `bash scripts/check-all.sh` 在该 head 上复跑" in prompt
    assert "- 门禁 `bash scripts/run-checks.sh` 在该 head 上复跑" not in prompt


def test_prompt_uses_run_checks_when_repo_only_has_it(monkeypatch):
    prompt = _qa_prompt(monkeypatch, _probe_entry(
        True, ["bash scripts/run-checks.sh"]))
    assert "门禁 `bash scripts/run-checks.sh` 在该 head 上复跑" in prompt


def test_prompt_degrades_explicitly_when_probe_unknown(monkeypatch):
    """探测未命中：显式标准降级（不得执行不存在的脚本 + 结论标注降级原因）。"""
    prompt = _qa_prompt(monkeypatch, _probe_entry(
        False, [], detail="not_found"))
    assert "门禁入口探测未命中" in prompt
    assert "gate_probe_missing" in prompt
    # 兜底路径不得把不存在的 run-checks 当成复跑命令下发
    assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" not in prompt
    assert "不得声称门禁通过" in prompt


# ---------------------------------------------------------------- #5276 接线


def test_prompt_consumes_pre_dispatch_existing_scripts(monkeypatch):
    """映射/被审 head 探测均未命中时，消费 evt["_qa_gate_scripts_existing"]。

    Issue #5276 复审 Required：``_inject_qa_gate_script_probe`` 写入的预探测
    清单必须被单一入口消费——否则目标仓仅存 ``scripts/check-all.sh`` 时，
    prompt 反而按降级段下发不存在的 ``scripts/run-checks.sh``。
    """
    evt = _qa_evt()
    evt["_qa_gate_scripts_existing"] = ["scripts/check-all.sh"]
    _with_probe(monkeypatch, _probe_entry(False, [], detail="not_found"))
    prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
    assert "门禁 `bash scripts/check-all.sh` 在该 head 上复跑" in prompt
    assert "门禁入口探测未命中" not in prompt
    # 优先级不变：被审 head 门禁探测命中时不受 candidates 影响
    evt2 = _qa_evt()
    evt2["_qa_gate_scripts_existing"] = ["scripts/run-checks.sh"]
    _with_probe(monkeypatch, _probe_entry(True, ["make lint"]))
    prompt2 = build_devops_agent_prompt(evt2, [], "", ["qa"], agent_type="qa")
    assert "make lint" in prompt2
    assert "scripts/run-checks.sh" not in prompt2


def test_resolve_existing_scripts_falls_back_to_degradation_when_empty(monkeypatch):
    """预探测清单为空 → 仍走标准降级（不得把空清单当命中）。"""
    _with_probe(monkeypatch, _probe_entry(False, [], detail="not_found"))
    plan = pb._resolve_review_gate_plan(
        "gitcode:owner/repo", 5276, {}, candidates=[])
    assert plan["source"] == SOURCE_DEGRADED
    assert plan["commands"] == []


# ---------------------------------------------------------------- 派发前探测


def test_probe_returns_only_existing_candidates_in_order(monkeypatch):
    from src.domains.runtime.vcs import repo_scripts
    from src.domains.runtime.vcs import api_client

    class _Client:
        def __init__(self, files):
            self._files = files

        def get_file(self, path, ref=""):
            if path in self._files:
                return {"content": "#!/bin/bash\n", "endpoint": "contents"}
            return {"content": "", "endpoint": ""}

    existing = api_client.create_client
    monkeypatch.setattr(
        repo_scripts, "QA_GATE_SCRIPT_CANDIDATES",
        ["scripts/check-all.sh", "scripts/run-checks.sh"])
    monkeypatch.setattr(
        api_client, "create_client", lambda repo_key, token="": _Client(
            {"scripts/run-checks.sh"}))
    try:
        got = repo_scripts.probe_qa_gate_scripts(
            "gitcode:owner/repo", ref="a" * 40)
    finally:
        monkeypatch.setattr(api_client, "create_client", existing)
    assert got == ["scripts/run-checks.sh"]


def test_inject_qa_gate_script_probe_only_for_qa_with_pr(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.vcs import repo_scripts

    calls = []

    def _fake_probe(repo_key, ref="", token=""):
        calls.append((repo_key, ref))
        return ["scripts/check-all.sh"]

    monkeypatch.setattr(repo_scripts, "probe_qa_gate_scripts", _fake_probe)

    qa_evt = _qa_evt()
    event_pipeline._inject_qa_gate_script_probe(qa_evt, "gitcode:owner/repo", "qa")
    assert qa_evt["_qa_gate_scripts_existing"] == ["scripts/check-all.sh"]
    assert calls == [("gitcode:owner/repo", "a" * 40)]

    # 非 qa 不探测
    coding_evt = _qa_evt()
    event_pipeline._inject_qa_gate_script_probe(coding_evt, "gitcode:owner/repo", "coding")
    assert "_qa_gate_scripts_existing" not in coding_evt
    assert len(calls) == 1


def test_create_failed_task_probes_and_persists_real_gate_script(monkeypatch):
    """失败快照/重派路径必须同样解析真实门禁命令（QA 复审 Required）。

    `_create_failed_task` 落库的 prompt 会被 direct_executor 的 `_reused_prompt`
    直接复用，不重建；故 prompt 必须经单一入口按探测结果解析真实门禁命令，
    否则目标仓库仅有 ``scripts/run-checks.sh`` 时会以降级/死命令下发。
    """
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.vcs import repo_scripts
    from src.kernel.session_manager import db, db_lock

    repo = "gitcode:owner/test-5276-failed-snapshot"
    seq = 95276

    def _clean():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo,))
            db.commit()

    _clean()
    try:
        monkeypatch.setattr(
            repo_scripts, "probe_qa_gate_scripts",
            lambda repo_key, ref="", token="": ["scripts/run-checks.sh"])
        # 门禁段单一入口按探测结果解析（#5409 复审后的 prompt 语义面）
        monkeypatch.setattr(pb, "_probe_review_gate", lambda *a, **k: _probe_entry(
            True, ["bash scripts/run-checks.sh"]))

        evt = {
            "type": "pull_request_opened",
            "repository": "owner/test-5276-failed-snapshot",
            "source": "gitcode",
            "repo_key": repo,
            "issue_id": "#5276",
            "payload": {"pull_request": {"number": 5276, "title": "t", "body": "b",
                                         "head": {"sha": "a" * 40, "ref": "feat/x"}}},
        }
        ep._create_failed_task(repo, seq, "qa", "opencode", "qa", skill_path="",
                               skill_id=0, evt=evt, issue_id="#5276", runtime_id=0)
        with db_lock:
            row = db.cursor().execute(
                "SELECT prompt FROM agent_tasks WHERE repo_key=? AND event_seq=?",
                (repo, seq)).fetchone()
        assert row is not None, "失败快照必须落库（重派唯一参数来源）"
        prompt = row[0] or ""
        assert "门禁 `bash scripts/run-checks.sh` 在该 head 上复跑" in prompt
        assert "门禁 `scripts/check-all.sh`" not in prompt
    finally:
        _clean()
