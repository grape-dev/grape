# Plan: Issue #7540

- 跨仓归属：deps.user_manages_repo（fail-closed）+ git_repo_api USER_SCOPE 入口守卫 + repos workspace 用户级归属与会话绑定仓库校验（fail-closed）。
- provider-configs：mgmt public provider 族改 `_any_cursor` 拓扑自适应；runtime credential ctx 读 runtime 域游标。
- IM 安装状态：mgmt 路由安装表读写迁到 mgmt public 任一拓扑原语；审计/通知 user id 用 norm_uid。
- 契约：git_repo_api 评论 id 归一（comment_id 模块 + 创建/列表/读取/参数校验）；production-release 路由前移；pending 详情 pipeline 形状补齐；autopilot 执行过滤对缺失任务行保持列表 200；settings 绑定同集合重写跳过可见性缓存门禁（幂等）；templates 未知平台回落自动选择。
- 数据/运维：迁移表 grape_t_scene_custom_env_jobs 补 table_ownership；scene_detect_jobs 暴露 TABLE；health 时间解析与重置赦免接受 Z 后缀。
