# Spec: Issue #8001 — M1-B1 角色枚举收编（11 处→kernel 派生，值域不变）+ 值域差集矩阵

## Objective

将 Python 侧清单第 1–11 项的角色枚举/白名单收编为从 kernel 单源 `src/kernel/agent_roles.py` 派生（`ROLES` + `role_to_legacy`，按需附加 `NON_ROLE_AGENTS` 成员），只改来源、不改任何值域，消除 `KNOWN_AGENT_ROLES` 与 `DISPATCHABLE_AGENTS` 双权威值域分叉。

## Scope

### In Scope

- `src/api/pipeline_constants.py` `DISPATCHABLE_AGENTS`
- `src/domains/runtime/engine/engine_select.py` `KNOWN_AGENT_ROLES`
- `src/domains/mgmt/routes/agents.py` `AGENT_TYPES`
- `src/domains/runtime/routes/pipeline.py` `AGENT_ORDER`
- `src/domains/runtime/storage/scene_sync.py` `_VALID_TAGS`
- `src/domains/mgmt/routes/skills.py` 两处技能类型值域
- `src/domains/mgmt/routes/knowledge.py` `VALID_AGENT_TYPES`
- `src/kernel/config.py` `_OFFICIAL_AGENT_TYPES`
- `src/kernel/scene_custom_env.py` `_SCOPE_AGENTS`
- `src/domains/runtime/migrations/issue_stage_backfill.py` `STAGE_WHITELIST`
- `src/domains/runtime/engine/cleanup.py` `_GIT_AGENTS`
- `src/domains/runtime/engine/repogit.py` `_GIT_AGENTS`（保持三名收窄）
- 新增 `tests/kernel/test_role_enums_derived.py`
- 新增 `docs/issue-7981/value-set-matrix.md`

### Out of Scope

- DB 写入值、SQL 字面量、API 出入参、registry/locales、前端、阶段矩阵。
- kernel 不 import domains。
- 不改任何值域与元组顺序。

## Technical Approach

五旧名统一 `tuple(role_to_legacy(r) for r in ROLES)`（列表用 list 推导保序）；含 `chat`/`auto`/`org`/`all`/`done` 的值域在原值域上附加对应成员；`repogit.py _GIT_AGENTS` 从内核角色名子集派生，保持 `coding/qa/sre` 三名收窄。断言测试逐成员（含元组顺序）对比原字面量，并验证模块来源为 kernel 派生。

## Acceptance Criteria

- [ ] R1 各收编点值域逐成员不变（含元组顺序），新测试全绿。
- [ ] R2 既有相关 A 类门禁测试不改断言全绿。
- [ ] R3 双树对照差分 0 新增失败。
- [ ] R4 `py_compile` + `check-arch.py` PASS + kernel 无循环依赖。
- [ ] R5 `docs/issue-7981/value-set-matrix.md` 落地，含 16 套值域差集矩阵。
- [ ] R6 `to_role` 别名命中计数首次调用产生预期命中。