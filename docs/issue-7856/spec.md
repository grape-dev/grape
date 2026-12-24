# Spec: Issue #7856 — M1-A1 流水线角色内核 src/kernel/agent_roles.py

## Objective
引入领域无关的五角色抽象层，作为全系统角色唯一权威；既有散点收编到内核归一口径，全链行为保持。

## Scope
### In Scope
- 新建 `src/kernel/agent_roles.py`：五角色常量、`ROLES`、`_ROLE_ALIASES`、角色属性集合、`NON_ROLE_AGENTS`、`to_role`、`role_to_legacy` 与旧值命中计数 hook。
- `engine_select.node_matches_agent_role` 在比较点经 `to_role` 归一，保留 id 优先 tag 兜底与裸返回值口径。
- `insight/track/store.py` 的 `_NODE_KIND_ALIASES` 由内核别名表生成，聚合枚举保持旧家族冻结。
- 新增 `tests/kernel/test_agent_roles.py` 覆盖双射、幂等透传、org 场景与反查。

### Out of Scope
- DB 写入值、SQL 字面量、API 入出参、值格式、registry/locales/前端与语义特判。
- 值域分叉合并、其他散点替换与 metrics 完整实现。

## Acceptance Criteria
- [ ] `to_role` 全函数、幂等，未知值与非角色 agent 原样透传。
- [ ] 旧五名与五角色一一对应，`role_to_legacy` 可反查。
- [ ] org 场景 `{id: org_dispatch, tag: coding}` 行为与改造前一致。
- [ ] 既有相关测试不改断言全绿，`py_compile` 与架构检查通过。