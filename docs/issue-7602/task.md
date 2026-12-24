# Task: Issue #7602

- [ ] T1（红）`tests/kernel/test_issue_7602_business_probe_stages.py`：慢 health + 可达
      issues 仍判可达；预算耗尽时 issues 带 status/attribution 且无 `skipped:`；
      纯 budget_exhausted 不递增 fail_streak；阶段归因指标可区分。
- [ ] T2（绿）`_probe_business_api` 分阶段预算（health 封顶 `min(1.0, budget/3)`）
      与按阶段 cap 判 timeout。
- [ ] T3（绿）`budget_exhausted/probe_budget` 归因 + 候选级归因优先级
      denied > frontend_takeover > probe_budget + `_format_probe_stages` 渲染。
- [ ] T4（绿）纯预算耗尽不计入 `fail_streak`。
- [ ] T5（绿）`business_api_probe_metrics` 新增
      `probe_stage_total{stage,outcome,attribution}`、
      `probe_stage_budget_exhausted_total{stage}`、`denied_degraded` reason。
- [ ] T6 回归 #3766 / #6023 / #6536 / #6700 / prompt_builder 与 kernel 套件；`make lint`。
- [ ] T7 push `feat/issue-7602`、建 PR（base=dev-liufei）、Issue 评论、A2A QA。