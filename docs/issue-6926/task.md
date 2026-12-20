# Issue #6926 — 任务拆解

| # | 任务 | 状态 |
|---|------|------|
| 1 | `qa_gate.py` 新增 `_QA_DESCRIPTIVE_FAIL_RE` 与英文形态，规则 2 起整段前置剔除 | 完成 |
| 2 | `_qa_summary_verdict` 逐段剔除描述性失败字面（覆盖汇总行旁路） | 完成 |
| 3 | `qa_gate.py` 抽取 `_qa_fail_hits`/`_qa_regex_hits`，各失败路径透出 `hit_terms` | 完成 |
| 4 | 合入 409 detail/message 携带命中词 | 完成 |
| 5 | tasks complete 接受 `verdict` 并写入 structured_output | 完成 |
| 6 | 两份 openapi 副本同步 `verdict` + 纳入 request schema drift 守卫 | 完成 |
| 7 | 回归用例覆盖豁免/不放行/各失败路径 hit_terms/409/回执端到端 | 完成 |
| 8 | 自审查 + pre-pr 增量检查 | 本轮执行 |
| 9 | push 更新 PR + 评论 + A2A QA | 本轮执行 |