# Issue #8006 方案设计

## 修改点
1. `overview.visible_repo_keys`
   - 个人作用域直接使用 `user_repos` 缓存行键，不再走含收藏/凭据健康投影的全量 `_filter_repos`。
   - 团队作用域保留 `_filter_repos(..., org_id=org_id)` 做组织隔离。
   - 两作用域统一并入 `org_managed_repos(uid, scope_org)` 托管关系兜底（团队作用域严格限定当前组织）；个人作用域继续保留 `list_owned_managed_repos` owner 兜底。
   - 各来源失败互相隔离，仅 `LockAcquireTimeout` 向上抛出（全局处理为可重试 503），其余异常记日志并 fail-closed。
2. `mgmt.repo_visibility` / `mgmt.user.db.list_owned_managed_repos` / `_filter_repos`
   - 在 fail-closed 的 `except Exception` 前放行 `LockAcquireTimeout`，使瞬时锁超时不被读成「无可见仓库」。

## 测试 seam
- `overview.visible_repo_keys(user)` 与 `overview._scope_keys(user, repo)`。
- 路由 seam：`GET /api/obs/runtimes/history`。
- 新增 `tests/insight/test_issue_8006_obs_repo_visibility.py` 覆盖：团队组织列表投影异常时组织托管仓仍可见、锁超时透传、路由等价请求 200、越权仓库仍 404。

## 风险
- 不在可见性判据中引入新的授权来源：组织兜底走 `org_member` 关系，个人兜底沿用既有 owner 关系。