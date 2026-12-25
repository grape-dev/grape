# Issue #8006 任务拆解

1. 新增可见性回归测试（红）：团队组织投影失败兜底、锁超时透传、路由 200/404 契约。
2. 修改 `overview.visible_repo_keys` 解析与兜底。
3. 放行 `mgmt` 可见性读取路径中的 `LockAcquireTimeout`。
4. 运行新增测试与相关回归，自审查，提交并推送，创建 PR 并通知 QA。