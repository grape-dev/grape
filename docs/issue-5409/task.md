# Task — Issue #5409

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 新增门禁探测/映射/渲染模块 | `src/kernel/review_gate.py` | done |
| 2 | QA prompt gate 段改为探测式门禁链 + 映射优先 | `src/kernel/prompt_builder.py` | done |
| 3 | 模板层仓库→门禁命令映射样例（含 VOD check-flyway） | `configs/review-gate-mapping.example.json` | done |
| 6 | 生成侧仓库门禁资产预探测（VCS contents） | `src/domains/runtime/engine/repogit.py` | done |
| 7 | 场景 custom_fields.REVIEW_GATE_COMMANDS 可写路径接入 | `src/kernel/prompt_builder.py` | done |
| 4 | 探测分支 + 映射 + 场景/文件端到端 + prompt 集成回归用例 | `tests/kernel/test_issue_5409_review_gate_probe.py`、`tests/runtime/test_issue_5409_gate_asset_probe.py` | done |
| 5 | 门禁：pytest + `make lint` + `check-arch.py` | — | done |