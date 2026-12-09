# Task: Issue #5187

- [x] T1 `scene_skill_scope.evaluate`：owner 可用性判定 + 名字分支显式绑定放行（source=name_user_owner）。
- [x] T2 `scene_targets._node_scope_check`：透出 suggestion / rebind_candidates。
- [x] T3 `fill_scene_nodes_skill_id`：显式 user 档绑定存名必存 id；create/update 链路透传 user_id。
- [x] T4 `scripts/backfill_scene_nodes_skill_id.py`：回填覆盖 user 档显式绑定（仓库属主账号候选）。
- [x] T5 新增 `tests/mgmt/test_issue_5187_scene_user_skill_owner.py` 并回归 #1722/#1758/#4040/#4041/#3914。
- [x] T6 `python3 scripts/check-arch.py` 通过。
