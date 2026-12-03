# Issue #5357 任务拆解

- [x] 新增生命周期判定 `check_issue_lifecycle` 与留痕 `record_dispatch_block_skip`
- [x] repo_key 增加 `A2A_TASK_CANCELLED` / `A2A_TASK_FAILED` / `A2A_ISSUE_CLOSED`
- [x] `POST /api/a2a` closed 门禁切换为生命周期门禁并回填上下文/恢复指引
- [x] 保留 #4933 级联取消可恢复放行
- [x] 更新响应契约与 OpenAPI/help 文档
- [x] 新增自动化测试并跑回归
- [ ] QA 复审