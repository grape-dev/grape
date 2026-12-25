# Plan: Issue #7856

## 设计要点
- `src/kernel/agent_roles.py` 只依赖标准库，不 import domains；别名表覆盖五角色及其全部旧同义词。
- `to_role` 精确匹配别名后归一，未知值原样返回；旧值命中时累计计数并输出 debug 日志。
- `role_to_legacy` 以五角色反查开发域旧名，未知值透传。
- `engine_select.node_matches_agent_role` 仅在比较点对两侧调用 `to_role`，`node_agent_role` 返回值保持原值。
- `insight/track/store.py` 的 `_NODE_KIND_ALIASES` 由内核 `_ROLE_ALIASES` + `role_to_legacy` 生成，冻结旧聚合枚举。

## 验证
- `python3 -m pytest tests/kernel/test_agent_roles.py tests/mgmt/test_issue955_scene_node_role_validation.py tests/insight/test_track_obs_defects.py -q`
- `python3 -m py_compile src/kernel/agent_roles.py src/domains/runtime/engine/engine_select.py src/domains/insight/track/store.py`
- `python3 scripts/check-arch.py`