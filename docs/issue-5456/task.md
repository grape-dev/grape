# Issue #5456 任务拆解

- [x] 审计/原因码单一实现（scene_custom_env：injected_empty/scope_excluded/lost-audit helper）
- [x] 场景注入审计接入（event_pipeline，复用 helper）
- [x] autopilot 注入审计接入（scheduler，复用 helper）
- [x] 只读自查接口（runtime routes：来源自适应/scope/空值/fields 必填）
- [x] autopilot 密文占位保留旧值（mgmt routes，原始丢失根因）
- [x] 删除 scene_precheck 死原因码注册并如实更新 spec/plan
- [x] 新增回归测试（含原始丢失端到端、scope/空值/autopilot/lost 日志）

## QA 复审（head 5be96c1a）修复

- [x] direct 模式回写 `autopilot_executions.agent_task_id`（scheduler 与 remote 共用 helper）
- [x] 审计来源按 `is_autopilot_issue_ref` 判定，合成键直接还原任务 id，跳过默认场景回退
- [x] 配置来源读取失败标 `unknown`（不再谎报 `not_configured`），响应带 `degraded/degraded_reasons`
- [x] 任务失败/失败收尾返回结构化 `env_audit`（reason_code + 字段名，不含值）
- [x] `custom_fields` 按列名读取（新增 mgmt public 命名查询，去除 trow[10] 魔法下标）
- [x] 掩码/空值保留旧值抽 `scene_custom_env.preserve_custom_field_values`，autopilot/scenes 共用
- [x] 测试覆盖默认场景回退、direct 无 agent_task_id、来源读取降级、direct 回写
