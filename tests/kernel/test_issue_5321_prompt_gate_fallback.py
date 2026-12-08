"""Issue #5321：QA 被审 PR head 锚点门禁不再无条件假设存在 `scripts/run-checks.sh`。

Issue #5409 复审后，锚点门禁段收敛为单一入口：映射优先 + 复用
`repogit.probe_gate_entry` 按被审 head ref 探测（校验 Makefile 目标、缺失回退
组成脚本）。旧 #5321 静态「存在/不存在」双分支清单已删除，避免一次 QA prompt
同时呈现多套相互矛盾的门禁口径。本用例改校验统一段与探测驱动行为。
"""
from __future__ import annotations

from src.kernel.ports import pipeline as pipeline_port


def _review_evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": "gitcode:owner/repo",
        "issue_id": "#5321",
        "payload": {"pull_request": {
            "number": 11769, "title": "t", "body": "b",
            "head": {"sha": "a" * 40, "ref": "feat/x"},
        }},
    }


def _prompt(monkeypatch, probe_result):
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping",
        lambda *a, **k: [])
    monkeypatch.setattr(pipeline_port, "probe_gate_entry",
                        lambda *a, **k: dict(probe_result))
    from src.kernel.prompt_builder import build_devops_agent_prompt
    return build_devops_agent_prompt(_review_evt(), [], "", ["qa"], agent_type="qa")


def test_prompt_has_single_unified_gate_section(monkeypatch):
    """不再保留旧 #5321 静态段，门禁段只有一套。"""
    prompt = _prompt(monkeypatch, {
        "found": False, "detail": "not_found", "pr_commands": []})
    assert prompt.count("## PR 审查门禁") == 1
    assert "门禁入口按仓库形态判断是否存在" not in prompt
    assert "存在 → 直接执行该脚本（`scripts/run-checks.sh`）" not in prompt


def test_prompt_probe_hit_runs_probed_entry(monkeypatch):
    """探测命中 run-checks.sh → 复跑该脚本（探测驱动，非无条件假设）。"""
    prompt = _prompt(monkeypatch, {
        "found": True, "command": "bash scripts/run-checks.sh",
        "commands": ["bash scripts/run-checks.sh"],
        "path": "scripts/run-checks.sh", "detail": "candidate", "pr_commands": []})
    assert "门禁 `bash scripts/run-checks.sh`" in prompt
    assert "`scripts/run-checks.sh` 在该 head 上复跑" not in prompt


def test_prompt_probe_miss_does_not_hardcode_script(monkeypatch):
    """探测未命中 → 不得下发不存在的 run-checks.sh，按标准降级记录。"""
    prompt = _prompt(monkeypatch, {
        "found": False, "detail": "not_found", "pr_commands": []})
    assert "门禁入口探测未命中" in prompt
    assert "不得执行不存在的 `scripts/run-checks.sh`" in prompt
    assert "未发现门禁脚本，采用 <替代验证方式>" in prompt