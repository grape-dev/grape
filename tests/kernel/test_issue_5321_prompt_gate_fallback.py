"""Issue #5321：QA 被审 PR head 锚点门禁改为语义存在性判断。

背景：#4842 的 prompt 硬编码「门禁 `scripts/run-checks.sh` 在该 head 上复跑」，
但并非所有仓库都有该脚本；无脚本仓库会因不存在入口空转/误报。修复后 prompt
改为按仓库形态判断：

1. 存在 `scripts/run-checks.sh` → 直接执行该脚本；
2. 不存在 → 至少执行组成门禁（`make lint` + `scripts/check-arch.py` +
   `scripts/check-openapi-endpoints.py` + 相关 pytest），这只是最小集，
   并非 `scripts/check-all.sh` 全量（后者另含 i18n/CSS/密钥/危险 DDL/F811/
   前端棘轮等门禁，且不含 make lint / check-arch.py）。

本用例覆盖两分支指引均在 prompt 中且不再有无条件引用。

跑法：``python3 -m pytest -q tests/kernel/test_issue_5321_prompt_gate_fallback.py``
"""
from __future__ import annotations

from src.kernel.prompt_builder import build_devops_agent_prompt

RK = "gitcode:owner/repo"
ISSUE = "5321"


def _review_evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {
            "number": 11769, "title": "t", "body": "b",
            "head": {"sha": "a" * 40, "ref": "feat/x"},
        }},
    }


def _prompt():
    return build_devops_agent_prompt(_review_evt(), [], "", ["qa"], agent_type="qa")


def test_prompt_anchor_uses_presence_check_not_unconditional_script():
    """锚点不再无条件要求 run-checks.sh，而是先判断存在性。"""
    prompt = _prompt()
    assert "门禁入口按仓库形态判断是否存在 `scripts/run-checks.sh`" in prompt
    assert "`scripts/run-checks.sh` 在该 head 上复跑" not in prompt


def test_prompt_script_present_branch_runs_script():
    """脚本存在分支：直接执行 run-checks.sh。"""
    prompt = _prompt()
    assert "存在 → 直接执行该脚本（`scripts/run-checks.sh`）" in prompt


def test_prompt_script_absent_branch_runs_composed_gates():
    """脚本不存在分支：执行最小组成门禁，且不宣称与 check-all.sh 全量等价。"""
    prompt = _prompt()
    assert "不存在 → 至少执行以下组成门禁（最小集，非全量）" in prompt
    for gate in (
        "`make lint`",
        "`python3 scripts/check-arch.py`",
        "`python3 scripts/check-openapi-endpoints.py`",
        "相关 pytest",
        "`scripts/check-all.sh` 另含 i18n/CSS/密钥/危险 DDL/F811/前端棘轮等门禁",
    ):
        assert gate in prompt, gate
    assert "口径一致" not in prompt
