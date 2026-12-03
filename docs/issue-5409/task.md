# Task — Issue #5409

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 新增门禁探测/映射/渲染模块 | `src/kernel/review_gate.py` | done |
| 2 | QA prompt gate 段改为探测式门禁链 + 映射优先 | `src/kernel/prompt_builder.py` | done |
| 3 | 模板层仓库→门禁命令映射样例 | `configs/review-gate-mapping.example.json` | done |
| 4 | 三分支 + 映射 + prompt 集成回归用例 | `tests/kernel/test_issue_5409_review_gate_probe.py` | done |
| 5 | 门禁：pytest + `make lint` + `check-arch.py` | — | done |