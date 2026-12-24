# Issue #7871 — 组织仓未出现在 /user/repos 时同组织成员看不到该仓

Target branch: `arch-weekly-11-yaw`

## 目标

让「个人创建后转入组织、上游 `/user/repos` 不返回」的组织仓，对同组织且有权限的成员在 Grape 可见（仓库列表 / 需求中心，`/api/repos/managed` 可查）。

## 范围

- 修改 `src/domains/mgmt/user/repo_manager.py::fetch_repos_with_role`：在 `/user/repos` 分页拉取后，按当前令牌用户所属组织补拉 `/orgs/<org>/repos`，与 `/user/repos` 结果按 `full_name` 并集去重。
- 组织列表复用 `fetch_user_orgs`（`/users/{login}/orgs`），组织仓库分页复用 `fetch_org_repos`（`/orgs/{owner}/repos`）。
- 组织仓 `is_admin` 取列表项 `permission.admin`，缺失保守为 `False`；`/user/repos` 条目优先（保留原有权限语义）。
- 组织补拉失败（401/403/限流/超时/异常）只 warning 并跳过，保留 `/user/repos` 结果；`/user/repos` 本身失败按原语义抛出。
- 上限：组织数 ≤20，每组织 ≤10 页。
- 不改权限判定、托管归属、组织过滤、`routes/repos.py`、`db.py` 与 `GitCodeProvider` 委托契约。

## 验收标准

- 该类组织仓同步后，该组织且有权限用户均有 `user_repos` 行。
- 这类用户查 `/api/repos/managed` 可见该仓（不要求 `is_join=1`）。
- 上游 401/限流等同步失败不影响该平台既有缓存行。
- 非组织成员、无权限用户不会多出可见仓。
- 组织补拉超时/异常有降级且不阻断主流程。
- `tests/mgmt` 同步用例通过，新增测试覆盖并集、降级与权限边界。