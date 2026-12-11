"""Issue #5317：QA 任务模板门禁入口/解释器口径对齐。

覆盖：
- prompt 模板不再引用不存在的 `scripts/run-checks.sh`，统一为 `scripts/check-all.sh`；
- 入口缺失 / 解释器不可用必须给可区分的显式环境报错，不误判为代码回归；
- 派发 qa 任务注入 `GRAPE_PYTHON`（默认 `/opt/grape/.venv/bin/python`，可被环境覆盖）；
- `scripts/check-all.sh` 解释器候选补入部署 venv。
"""
from __future__ import annotations

import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
RK = "gitcode:owner/repo"


def _qa_review_evt() -> dict:
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": "#5317",
        "payload": {"pull_request": {
            "number": 11769, "title": "t", "body": "b",
            "head": {"sha": "a" * 40, "ref": "feat/issue-5317"},
        }},
    }


def test_prompt_has_no_gate_command(monkeypatch):
    """门禁段已从 QA prompt 移除：探测命中也不下发复跑命令。"""
    import src.kernel.prompt_builder as pb
    from src.kernel.prompt_builder import build_devops_agent_prompt

    monkeypatch.setattr(pb, "_probe_review_gate", lambda *a, **k: {
        "found": True, "path": "scripts/check-all.sh",
        "command": "bash scripts/check-all.sh",
        "commands": ["bash scripts/check-all.sh"], "detail": "candidate",
        "pr_commands": []})
    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "## PR 审查门禁" not in prompt
    assert "在该 head 上复跑" not in prompt
    assert "scripts/check-all.sh" not in prompt
    assert "scripts/run-checks.sh" not in prompt


def test_prompt_injects_no_gate_and_keeps_python_env_contract(monkeypatch):
    import src.kernel.prompt_builder as pb
    from src.kernel.prompt_builder import build_devops_agent_prompt
    from src.domains.runtime.pipeline import event_pipeline as epl

    monkeypatch.setattr(pb, "_probe_review_gate", lambda *a, **k: {
        "found": False, "path": "", "command": "", "commands": [],
        "detail": "not_found", "pr_commands": []})
    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "门禁入口探测未命中" not in prompt
    assert "gate_probe_missing" not in prompt
    assert "不得声称门禁通过" not in prompt

    # 解释器口径：#5409 复审后 prompt 不再内联 export 段，GRAPE_PYTHON 注入收敛到
    # 任务 env（环境段）——默认部署 venv，可被 GRAPE_TASK_PYTHON/GRAPE_PYTHON 覆盖。
    monkeypatch.delenv("GRAPE_TASK_PYTHON", raising=False)
    monkeypatch.delenv("GRAPE_PYTHON", raising=False)
    env: dict = {}
    epl._inject_task_python_env(env, "qa")
    assert env["GRAPE_PYTHON"] == "/opt/grape/.venv/bin/python"


def test_inject_task_python_env_qa_default(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as epl

    monkeypatch.delenv("GRAPE_TASK_PYTHON", raising=False)
    monkeypatch.delenv("GRAPE_PYTHON", raising=False)
    env: dict = {}
    epl._inject_task_python_env(env, "qa")
    assert env["GRAPE_PYTHON"] == epl.DEFAULT_TASK_PYTHON
    assert epl.DEFAULT_TASK_PYTHON == "/opt/grape/.venv/bin/python"


def test_inject_task_python_env_respects_override_and_existing(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as epl

    monkeypatch.setenv("GRAPE_TASK_PYTHON", "/custom/venv/bin/python")
    env: dict = {}
    epl._inject_task_python_env(env, "qa")
    assert env["GRAPE_PYTHON"] == "/custom/venv/bin/python"

    existing = {"GRAPE_PYTHON": "/scene/venv/bin/python"}
    epl._inject_task_python_env(existing, "qa")
    assert existing["GRAPE_PYTHON"] == "/scene/venv/bin/python"


def test_inject_task_python_env_only_for_qa(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as epl

    monkeypatch.delenv("GRAPE_TASK_PYTHON", raising=False)
    monkeypatch.delenv("GRAPE_PYTHON", raising=False)
    env: dict = {}
    epl._inject_task_python_env(env, "coding")
    assert "GRAPE_PYTHON" not in env


def test_dispatch_paths_wire_python_injection():
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime.engine import direct_executor

    assert "_inject_task_python_env(env, agent_type)" in inspect.getsource(epl.build_task_env)
    assert "_inject_task_python_env(env_extra, agent_type)" in inspect.getsource(epl)
    assert "_inject_task_python_env(env_extra, agent_type)" in inspect.getsource(
        direct_executor._execute_agent_inner)


def test_check_all_includes_deploy_venv_candidate():
    text = (ROOT / "scripts" / "check-all.sh").read_text(encoding="utf-8")
    assert '"/opt/grape/.venv/bin/python"' in text
    deploy_pos = text.index('"/opt/grape/.venv/bin/python"')
    fallback_pos = text.index('"python3"')
    assert deploy_pos < fallback_pos