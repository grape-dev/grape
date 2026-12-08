# Issue #5207 需求文档：redispatch 支持 refresh_binding

## 背景

redispatch（重派）设计为「重放原事件」，复用原事件/任务载荷里的 skill/engine 绑定。
用户在修改场景节点 skill/engine 绑定后执行 redispatch，任务日志仍显示旧绑定
（`[skill] source: bound=<旧技能>`），产生「换了 skill 也没用」的误判与无效排查。
只有 a2a redo（生成新事件）才按新绑定执行，但 redispatch 语义与日志未声明这一点。

## 目标

1. redispatch 入参新增 `refresh_binding` 选项（布尔，默认 `false` 保持现状）；
   `true` 时按场景当前 skill/engine 绑定重建任务载荷。
2. redispatch 返回体与任务日志显式标注本次生效 skill/engine 及来源
   （`original_payload` / `refreshed`），绑定缺失时沿用原载荷并标注降级。
3. 文档说明 redispatch（原样重放）与 a2a redo（生成新事件按新绑定执行）的语义差异。

## 范围

### In Scope

- `POST /api/events/{seq}/redispatch` 新增 `refresh_binding` 查询参数。
- 场景当前节点 skill 名、权威 `skill_id` 读取与任务 skill/prompt 刷新。
- 回执新增 `binding_source` / `binding_degraded` / `effective_skill` /
  `effective_skill_id` / `engine_source` / `effective_engine` 字段。
- redispatch 任务日志打印绑定来源与降级标记。
- 文档补充 redispatch 与 a2a redo 的语义差异。

### Out of Scope

- 不改 a2a redo 现有行为。
- 不改场景/节点绑定配置本身。
- 不改前端页面呈现。

## 验收标准

- [ ] `refresh_binding=false`（默认）行为与现状一致，沿用原载荷，日志标注
      `binding_source=original_payload`。
- [ ] `refresh_binding=true` 时按场景当前 skill 绑定执行，日志/回执标注
      `binding_source=refreshed` 并显示新 skill。
- [ ] redispatch 返回体与任务日志包含生效 skill/engine 及来源标识。
- [ ] 场景绑定缺失/读取失败时沿用原载荷，回执 `binding_degraded=true`。
- [ ] 文档写明 redispatch 与 a2a redo 的语义差异。
- [ ] 新增测试覆盖两种 `refresh_binding` 取值，现有测试不新增失败。