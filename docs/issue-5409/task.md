> 状态说明：本文为 #5409 实施阶段的存档；`src/kernel/review_gate.py` 与派发期门禁预探测已随 QA prompt 门禁段移除而退役（PR #3638）。

# Task — Issue #5409

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 新增门禁探测/映射/渲染模块 | `src/kernel/review_gate.py` | done |
| 2 | QA prompt gate 段收敛为单一门禁段（映射优先 + 被审 head 探测） | `src/kernel/prompt_builder.py` | done |
| 3 | 模板层仓库→门禁命令映射样例（含 VOD check-flyway） | `configs/review-gate-mapping.example.json` | done |
| 6 | 复用并增强基线 `probe_gate_entry`（Makefile 目标校验 + 组成脚本回退），删除默认分支资产探测 | `src/domains/runtime/engine/repogit.py` | done |
| 7 | 场景 custom_fields.REVIEW_GATE_COMMANDS 可写路径接入 | `src/kernel/prompt_builder.py` | done |
| 4 | 单一门禁口径 + 空 Makefile 目标回退 + 映射 + 场景/文件端到端回归用例 | `tests/kernel/test_issue_5409_review_gate_probe.py`、`tests/runtime/test_issue_5409_gate_asset_probe.py`、`tests/kernel/test_issue_5321_prompt_gate_fallback.py` | done |
| 5 | 门禁：pytest + `make lint` + `check-arch.py` | — | done |