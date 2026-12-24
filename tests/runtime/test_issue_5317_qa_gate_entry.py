"""Issue #5317：QA 任务模板门禁入口/解释器口径对齐。

覆盖：
- prompt 不再下发任何仓库门禁命令（门禁结论由 CI 承担）；
- 入口缺失 / 解释器不可用必须给可区分的显式环境报错，不误判为代码回归；
- 派发 qa 任务注入 `GRAPE_PYTHON`（默认 `/opt/grape/.venv/bin/python`，可被环境覆盖）；
- `scripts/check-all.sh` 解释器候选补入部署 venv。
"""
from __future__ import annotations

import inspect
import os
import subprocess
from pathlib import Path

import pytest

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


def test_prompt_has_no_gate_command():
    """门禁段已从 QA prompt 移除：prompt 不下发任何仓库门禁命令。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "## PR 审查门禁" not in prompt
    assert "在该 head 上复跑" not in prompt
    assert "scripts/check-all.sh" not in prompt
    assert "scripts/run-checks.sh" not in prompt


def test_prompt_injects_no_gate_and_keeps_python_env_contract(monkeypatch):
    from src.kernel.prompt_builder import build_devops_agent_prompt
    from src.domains.runtime.pipeline import event_pipeline as epl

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


def test_inject_task_python_env_qa_and_coding(monkeypatch):
    """Issue #7034：coding 与 qa 同口径注入，两者都要 >= 3.12 解释器跑仓库脚本。"""
    from src.domains.runtime.pipeline import event_pipeline as epl

    monkeypatch.delenv("GRAPE_TASK_PYTHON", raising=False)
    monkeypatch.delenv("GRAPE_PYTHON", raising=False)
    for agent_type in ("qa", "coding"):
        env: dict = {}
        epl._inject_task_python_env(env, agent_type)
        assert env.get("GRAPE_PYTHON"), agent_type


def test_dispatch_paths_wire_python_injection():
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.domains.runtime.engine import direct_executor

    assert "_inject_task_python_env(env, agent_type)" in inspect.getsource(epl.build_task_env)
    assert "_inject_task_python_env(env_extra, agent_type)" in inspect.getsource(epl)
    assert "_inject_task_python_env(env_extra, agent_type)" in inspect.getsource(
        direct_executor._execute_agent_inner)


def test_helper_selects_the_deploy_venv_interpreter():
    deploy = Path("/opt/grape/.venv/bin/python")
    competing = (ROOT / ".venv" / "bin" / "python",
                 Path.home() / "grape" / ".venv" / "bin" / "python")
    if not deploy.exists() or any(p.exists() for p in competing):
        pytest.skip("部署 venv 缺失或仓内/家目录 venv 并存：候选优先级由 grape-python.sh 候选链决定")
    env = {k: v for k, v in os.environ.items() if k != "GRAPE_PYTHON"}
    env["PATH"] = "/usr/bin:/bin"
    r = subprocess.run(["bash", str(ROOT / "scripts" / "grape-python.sh")],
                       capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    assert Path(r.stdout.strip()).resolve() == deploy.resolve()