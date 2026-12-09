"""Issue #5264：QA 任务锚点探测被审仓库门禁脚本并支持明确降级。

被审仓库无 `scripts/run-checks.sh` 时，锚点不得再下发不可执行复跑指令，而应注入
降级段落（优先 PR 描述声明的测试命令；无声明时要求显式记录替代验证方式与降级原因）。

覆盖：
- repogit.probe_gate_entry 命中/约定入口/异常降级；
- prompt 命中（保留复跑指令，无降级段落）；
- prompt 未命中且 PR 有声明命令；
- prompt 未命中且无声明（「未发现门禁脚本，采用 <替代验证方式>」+ conclusion 标注）；
- 探测抛异常 → 降级且 #4842 head sha 一致性锚点仍在；
- sre 节点不受影响。

跑法：``python3 -m pytest -q tests/runtime/test_issue_5264_gate_probe_anchor.py``
"""
from __future__ import annotations

import pytest

from src.domains.runtime.engine import repogit
from src.kernel.ports import pipeline as pipeline_port

RK = "gitcode:owner/repo"
ISSUE = "5264"


# ---------------------------------------------------------------- 探测原语


def test_probe_hits_explicit_candidate(monkeypatch):
    def _read(repo_key, ref, rel_path, token=""):
        return "# gate\n" if rel_path == "scripts/run-checks.sh" else None

    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _read)
    out = repogit.probe_gate_entry(RK, "a" * 40)
    assert out["found"] is True
    assert out["path"] == "scripts/run-checks.sh"
    assert out["command"] == "bash scripts/run-checks.sh"
    assert out["detail"] == "candidate"


def test_probe_falls_back_to_makefile_target(monkeypatch):
    def _read(repo_key, ref, rel_path, token=""):
        if rel_path == "Makefile":
            return "help: ## x\n\ntest: ## run\n\tpytest\n\nlint: ## lint\n\tpython -m x\n"
        return None

    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _read)
    out = repogit.probe_gate_entry(RK, "b" * 40)
    assert out["found"] is True
    assert out["path"] == "Makefile"
    assert out["command"] == "make test"
    assert out["detail"] == "makefile_target"


def test_probe_degrades_to_pr_declared_commands(monkeypatch):
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api",
                        lambda *a, **k: None)
    monkeypatch.setattr(repogit, "_pr_declared_commands",
                        lambda *a, **k: ["python3 -m pytest -q"])
    out = repogit.probe_gate_entry(RK, "c" * 40, pr_number="11769")
    assert out["found"] is False
    assert out["detail"] == "not_found"
    assert out["pr_commands"] == ["python3 -m pytest -q"]


def test_probe_exception_degrades_not_found(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("api down")

    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _boom)
    out = repogit.probe_gate_entry(RK, "d" * 40)
    assert out["found"] is False
    assert out["path"] == ""
    assert out["detail"].startswith("probe_failed")


# ---------------------------------------------------------------- prompt 锚点


def _evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 11769, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }


def _prompt(monkeypatch, probe_result, agent_type="qa"):
    if isinstance(probe_result, Exception):
        def _probe(*a, **k):
            raise probe_result
    else:
        def _probe(*a, **k):
            return dict(probe_result)
    monkeypatch.setattr(pipeline_port, "probe_gate_entry", _probe)
    from src.kernel.prompt_builder import build_devops_agent_prompt
    return build_devops_agent_prompt(_evt(), [], "", [agent_type],
                                     agent_type=agent_type)


def test_prompt_hit_keeps_rerun_instruction(monkeypatch):
    prompt = _prompt(monkeypatch, {
        "found": True, "path": "scripts/run-checks.sh",
        "command": "bash scripts/run-checks.sh", "detail": "candidate",
        "pr_commands": [],
    })
    assert "门禁 `bash scripts/run-checks.sh`" in prompt
    assert "门禁入口探测未命中" not in prompt
    assert "未发现门禁脚本，采用 <替代验证方式>" not in prompt


def test_prompt_miss_with_declared_command_prefers_it(monkeypatch):
    prompt = _prompt(monkeypatch, {
        "found": False, "path": "", "command": "", "detail": "not_found",
        "pr_commands": ["make test"],
    })
    assert "门禁入口探测未命中" in prompt
    assert "优先复跑 PR 描述声明的测试命令" in prompt
    assert "`make test`" in prompt
    assert "gate_probe_missing: scripts/run-checks.sh" in prompt
    assert "不得执行不存在的 `scripts/run-checks.sh`" in prompt


def test_prompt_miss_without_declared_command_requires_explicit_degrade(monkeypatch):
    prompt = _prompt(monkeypatch, {
        "found": False, "path": "", "command": "", "detail": "not_found",
        "pr_commands": [],
    })
    assert "门禁入口探测未命中" in prompt
    assert "未发现门禁脚本，采用 <替代验证方式>" in prompt
    assert "`tasks complete` 的 `conclusion` 标注降级原因" in prompt
    assert "gate_probe_missing: scripts/run-checks.sh" in prompt


def test_prompt_probe_exception_degrades_and_keeps_head_anchor(monkeypatch):
    prompt = _prompt(monkeypatch, RuntimeError("api down"))
    # #4842 head sha 一致性锚点不回归
    assert "被审 PR head（一致性锚点）" in prompt
    assert "HEAD sha == pulls head.sha" in prompt
    assert "degraded_unverified" in prompt
    # 探测异常按未命中降级
    assert "门禁入口探测未命中" in prompt
    assert "probe_failed" in prompt
    assert "未发现门禁脚本，采用 <替代验证方式>" in prompt


def test_prompt_sre_unaffected(monkeypatch):
    prompt = _prompt(monkeypatch, {
        "found": False, "path": "", "command": "", "detail": "not_found",
        "pr_commands": [],
    }, agent_type="sre")
    assert "被审 PR head（一致性锚点）" not in prompt
    assert "门禁入口探测未命中" not in prompt