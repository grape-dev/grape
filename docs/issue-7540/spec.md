# Spec: Issue #7540 — dev 全量 r3 产品问题修复

## 目标
修复 dev 全量 r3 38 条产品问题，按 Issue 正文 1–25 条口径逐条对齐；恢复数据安全、错误分级、跨仓归属与 API 契约。

## 范围
- P0 market 同步链路：scene_market / plugin 同步链路只做增量 upsert，不删除既有条目或改变其 id。
- provider-configs：伪造 rta_ 401；无绑定空态 200；provider_id/active-sandboxes 不得 5xx。
- 跨仓越权：git-repo 透传与 repos workspace 对用户级身份校验仓库归属，非归属仓 403 repo_scope 且不泄露路径。
- 账号/安装状态：IM 安装状态写入走 mgmt 域原语（数字/UUID 账号均 200，跨用户 403）。
- 其他契约：autopilot create_task/executions、连败/扣分赦免、模板平台门禁、comment id 归一、sent/ok、挂单触发、绑定同集合重写幂等、segments 列表、releases 路由优先级、建任务 repo_key 422。

## 验收
- 对应回归测试全绿；P0 同步重放后既有 id 仍在；跨仓 403；契约逐条一致。
