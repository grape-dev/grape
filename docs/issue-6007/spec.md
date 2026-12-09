# Spec: Issue #6007 — 注入的 GRAPE_SCENE_ID 已失效导致 scenes detail 404

> 来源：Issue Agent Spec（Issue #6007 评论）| 基线分支 weekly-mys

## 目标
- 派发/运行时注入侧按**当前场景注册表**实时解析并注入有效 `GRAPE_SCENE_ID`，
  不再把场景重建前的旧 id 注入任务环境。
- `scenes detail` 对失效/不存在 scene id 返回同 scope/同名候选映射 + 结构化错误码，
  而非裸 404。
- 依赖 scene id 校验的 runbook 增加 `scenes detail` 404 时以 `scenes list` 反查的降级路径。

## 范围
- In：`src/domains/mgmt/pipeline_config.py`（注册表状态/候选/替代解析）、
  `src/api/session_store.py`、`src/domains/runtime/pipeline/event_pipeline.py`
  （注入与执行前校正）、`src/domains/mgmt/routes/scenes.py`（scenes detail 错误候选）、
  help 文档与仓内 runbook 降级步骤、新增回归测试。
- Out：场景节点编排语义、派发对象选择算法、历史失效 id 一次性批量迁移。

## 验收标准
- [ ] 场景重建后新派发任务 `GRAPE_SCENE_ID` 与注册表一致，`scenes detail` 不再 404。
- [ ] 传入失效 scene id 时，`scenes detail` 返回候选映射或结构化错误码而非裸 404。
- [ ] 依赖 scene id 校验的 runbook 具备 404 降级路径，流程不中断。
- [ ] 现有测试通过，新增用例覆盖重建后注入与失效 id 查询。