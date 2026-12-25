# Plan: Issue #8001

## 设计要点

- 唯一来源：`src/kernel/agent_roles.py` 的 `ROLES` 与 `role_to_legacy`。
- 有序元组/列表按 `ROLES` 顺序推导；集合保留原集合类型。
- 非角色成员按各处原值域显式附加，不做语义合并。
- `repogit.py` 以 `ROLE_GENERATOR/ROLE_VALIDATOR/ROLE_RELEASER` 三名子集推导，保持收窄值域。
- kernel 内部（`config.py`、`scene_custom_env.py`）只依赖 kernel 模块。

## 改动文件

- `src/api/pipeline_constants.py`
- `src/domains/runtime/engine/engine_select.py`
- `src/domains/mgmt/routes/agents.py`
- `src/domains/runtime/routes/pipeline.py`
- `src/domains/runtime/storage/scene_sync.py`
- `src/domains/mgmt/routes/skills.py`
- `src/domains/mgmt/routes/knowledge.py`
- `src/kernel/config.py`
- `src/kernel/scene_custom_env.py`
- `src/domains/runtime/migrations/issue_stage_backfill.py`
- `src/domains/runtime/engine/cleanup.py`
- `src/domains/runtime/engine/repogit.py`
- `tests/kernel/test_role_enums_derived.py`
- `docs/issue-7981/value-set-matrix.md`

## 验证

- `python3 -m pytest tests/kernel/test_role_enums_derived.py -q`
- `python3 -m pytest tests/mgmt/test_scene_sync.py tests/test_issue_3396_tag_domain.py tests/mgmt/test_issue955_scene_node_role_validation.py tests/runtime/test_pipeline.py -q`
- `python3 -m py_compile <changed py files>`
- `python3 scripts/check-arch.py`