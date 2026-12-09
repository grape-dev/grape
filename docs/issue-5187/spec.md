# Spec: Issue #5187 — 场景节点技能 scope 解析放宽与可操作提示

## 目标
修复 repo 级场景（如 `default`）中 issue 节点绑定 user 级技能时的解析：对「显式绑定且技能 owner 对当前仓库属主/操作者可用」的节点放行，使其进入 `valid_targets`；确实不可解析时给出可操作修法。

## 现状与根因
- `default` 场景 issue 节点绑定 `issue-triage-custom`（scope=user，owner_id=23），按名解析命中 user 档后被判 scope 不匹配 → `resolvable=false`、`valid_targets=[vod,coding,qa]`，VOD 无法 A2A 到 issue 环节。
- `fill_scene_nodes_skill_id` 按名回填固定 `allow_user=False`，user 级显式绑定永远补不上 `skill_id`。
- `_node_scope_check` 未透出可操作修法，前端/CLI 只能看到 `valid_targets` 少了目标。

## 范围
### In Scope
- `src/api/scene_skill_scope.py::evaluate`：区分显式绑定与按名隐式解析；显式绑定且 owner（仓库属主 / 操作者 / 场景归属）可用时放行并记录 `source/reason`；`skill_id` 分支保持 #4041 口径。
- `src/api/scene_targets.py::_node_scope_check`：`scope_check` 透出 `suggestion` 与 `rebind_candidates`。
- `src/domains/mgmt/pipeline_config.py::fill_scene_nodes_skill_id`：显式 user 档绑定存名必存 id，与判官同口径。
- 存量回填脚本 `scripts/backfill_scene_nodes_skill_id.py` 覆盖 user 档显式绑定。
- 新增 repo 场景 + user 级技能绑定解析单测，回归 #1722/#1758/#4041。

### Out of Scope
- 不改技能市场/分发流程、技能物化与运行时依赖安装。
- 不改变「无归属依据的按名 user 档仍拒绝」的整体原则。

## 验收标准
- [ ] `scenes detail --scene_id default --repo <复现仓库>` 的 issue 节点 `resolvable=true` 且进入 `valid_targets`。
- [ ] owner 不可用的 user 档技能按名解析仍拒绝（回归 #1722/#1758/#4041）。
- [ ] 不可解析节点 `scope_check` 返回 `suggestion`（调整 scope / 改绑 repo 或 official / 显式选择落 skill_id）与 `rebind_candidates`。
- [ ] 新增测试通过，全量相关回归通过。
