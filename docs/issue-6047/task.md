# Issue #6047 任务拆解

- [x] `check_issue_lifecycle` 归一 `state_source`（vcs / platform_task）+ 原始 detail
- [x] webhook 生命周期门禁顶层透出 `state_source`，detail 保留归一/原始来源
- [x] cancelled 门禁新增 force=true 逃生口（仅 VCS open；VCS closed 拒绝）
- [x] 历史 `_a2a_issue_cancelled` 门禁复用放行标记，避免二次拦截
- [x] 更新 `task_cancelled` hint（force 用法 + VCS closed 需 reopen）
- [x] 更新 response schema / OpenAPI / help 文档
- [x] 新增分支测试（cancelled/force/VCS closed/批量逐 Issue）并跑回归
- [ ] PR 创建与 QA 复审