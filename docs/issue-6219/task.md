# Tasks: Issue #6219

| # | 任务 | 状态 |
|---|------|------|
| 1 | `run_result_ingest`：段成判定 + 候选扫描 + 安全 run_id | 完成 |
| 2 | `run_result_ingest`：幂等入库 + 并发串行 + 看门狗兜底入口 | 完成 |
| 3 | `service_token`：scope 分段（旧格式兼容）+ persist 专属原语 | 完成 |
| 4 | 集成文档（vod 侧看门狗 / persist 入口 / 结果表唯一约束） | 完成 |
| 5 | 回归：兜底扫描、幂等、受限鉴权、兼容性 | 完成 |
| 6 | 自审查（5 轴 + 开源前置增量检查） | 待执行 |
| 7 | 建 PR + Issue 评论 + A2A QA | 待执行 |