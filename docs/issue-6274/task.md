# Issue #6274 — 任务拆解（task）

| # | 任务 | 状态 |
|---|------|------|
| 1 | 落 Spec / Plan / Task 文档（问题 1/2 结论 + 问题 3/4 方案） | ✅ |
| 2 | 问题 4：运行域 `autopilot_skill_candidates` + Autopilot 路由 `/skill-candidates` | ✅ |
| 3 | 问题 4：前端 AutopilotView 技能选择器改调新接口 + 版本棘轮同步 | ✅ |
| 4 | 问题 3：新增 `serial_pr_guard` 纯逻辑（阈值/解除串行/阻塞判定） | ✅ |
| 5 | 问题 3：运行域 `serial_pr_block_metrics` 读 events 生命周期 + 后序 issue 未建 PR 判定 | ✅ |
| 6 | 问题 3：observability 种子规则 + `_repo_metrics` 合并 + 建 PR 放行闸门接线 | ✅ |
| 7 | 问题 4：文档「定时任务技能选择」一节（auto ≠ 纯指令，写操作清单） | ✅ |
| 8 | 测试：问题 3/4 回归 + 前端棘轮；跑 lint / check-arch | ✅ |
| 9 | 自审查（5 轴 + 增量敏感扫描）→ commit → push → 建 PR → 评论 → A2A QA | ✅ |