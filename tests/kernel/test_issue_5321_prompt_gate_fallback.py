"""Issue #5321 / #5409：QA 审查 prompt 不再携带门禁段。

双轨审查只做静态合规与坏味道判定，门禁由场景/CI 独立承担；prompt 里因此
不再出现门禁命令、复跑要求或 gate 记录格式，也不触达仓库门禁探测端口。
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


def _prompt(monkeypatch):
    monkeypatch.setattr(
        pipeline_port, "probe_gate_entry",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("prompt must not probe gate")))
    from src.kernel.prompt_builder import build_devops_agent_prompt
    return build_devops_agent_prompt(_review_evt(), [], "", ["qa"], agent_type="qa")


def test_prompt_has_no_gate_section(monkeypatch):
    prompt = _prompt(monkeypatch)
    assert "## 被审 PR head（一致性锚点）" in prompt
    assert "## PR 审查门禁" not in prompt
    assert "gate_source:" not in prompt
    assert "在该 head 上复跑" not in prompt
    assert "门禁入口按仓库形态判断是否存在" not in prompt
    assert "scripts/run-checks.sh" not in prompt