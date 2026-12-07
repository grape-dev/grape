# Plan: Issue #5187

## 实现路径
1. `scene_skill_scope.evaluate` 新增 `owner_available(owner_id, repo_key, scene_id, operator_id)`：owner 等于当前操作者 / 仓库属主账号 / 场景归属账号之一即可用；解析不到一律不可用（fail-closed）。
2. 名字分支命中 user 档：owner 可用时返回 `ok=True`、`source="name_user_owner"` 并带全仓共享风险说明；否则维持 `_mismatch`（#1722/#1758）。`skill_id` 分支保持 #4041 放行口径；`evaluate` 新增可选 `operator_id`。
3. `scene_targets._node_scope_check` 在 `scope_check` 追加 `source` / `suggestion` / `rebind_candidates`，修法包含「调整 scope 为 repo / 改绑 repo 或 official / 显式选择落 skill_id」。
4. `fill_scene_nodes_skill_id`：先按 repo→official 回填；解析不到时按 `_fill_explicit_user_skill_id` 覆盖显式 user 档绑定（owner 可用才回填），与判官同判据。`create_custom_scene` / `update_custom_scene` 增加 `user_id` 透传，路由层传当前操作者。
5. 存量回填脚本补充仓库属主账号作为 owner 候选，覆盖 user 档显式绑定。
6. 新增 `tests/mgmt/test_issue_5187_scene_user_skill_owner.py`，回归 #1721/#1758/#4040/#4041/#3914。

## 兼容性
- 新增字段均为纯增量；旧调用方忽略 `source/suggestion/rebind_candidates`。
- 无归属依据的 user 档按名解析仍拒绝，不改变 #3789 派发名字降级只认 repo→official 的原则。
