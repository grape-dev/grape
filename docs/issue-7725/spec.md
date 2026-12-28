# Issue #7725 — 仓库默认场景读写与 dashboard/Issue 口径统一

- Target Branch: weekly-mys

## Objective
统一仓库默认场景（managed_repos.dev_scene）解析：以按 repo_key 落库的启用在用场景副本为唯一事实源，
dashboard dev_scene 与新建 Issue（未显式指定场景）使用同一 resolver；写路径校验、回读并失效缓存；
场景列表（含 fields=minimal）节点数与 dashboard scene_nodes 同口径。

## Acceptance Criteria
- 设置仓内默认场景后，dashboard dev_scene 与新建未显式指定场景 Issue 的 scene_id 一致。
- 默认场景变更后立即回读新值，新建 Issue 落库场景同步一致，无旧缓存。
- dev_scene 指向失效/非本仓场景时，dashboard 与 Issue 解析结果一致（确定性回退为空）。
- 场景列表接口（含 fields=minimal）node_count 等于实际节点数并与 dashboard scene_nodes 一致。
- 回归测试覆盖上述场景。
