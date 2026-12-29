# Task: Issue #6890 任务拆解

- [x] 新增派发期声明/注入/校验/审计模块（deploy/org/model/runtime）
- [x] 场景 custom_field 透传声明类型
- [x] 派发装配层统一执行四段（`_inject_scene_env` 尾段）
- [x] 部署业务变量派生与 `DEPLOY_ENV_MISSING`
- [x] 组织上下文成对注入与 `ORG_ID_MISSING`
- [x] 模型 `ai_models.image` 组装与缺组件标记
- [x] `GRAPE_PYTHON` 存在性/可执行性校验与降级
- [x] 审计落任务快照（env_extra）并暴露到任务详情/日志信息条
- [x] 前端信息条展示缺失变量
- [ ] QA 审查（创建 PR 后 A2A 交办）