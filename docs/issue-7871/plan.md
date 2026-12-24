# Issue #7871 — 实现方案

## 落点

`src/domains/mgmt/user/repo_manager.py::fetch_repos_with_role`。`/repos/member` 与 `/repos/sync` 共用 `_fetch_and_cache`，经 `create_provider(provider).fetch_repos_with_role` 自动获得并集结果，`routes/repos.py` / `db.py` / `gitcode.py` 无需改动。

## 步骤

1. `/user/repos` 分页与复核逻辑保持原样，失败仍向上抛出。
2. 新增组织补拉阶段：
   - 调用 `fetch_user_orgs(api_token, login=current_user, limit=max_orgs)` 复用当前用户 login、取所需前 N 个组织，整体异常 warning 后跳过组织阶段；
   - 上限与预算由 `USER_REPO_ORG_BACKFILL_{MAX_ORGS,MAX_PAGES,DEADLINE}` 控制（默认 20/10/20s），逐组织调用 `fetch_org_repos(api_token, org, page, per_page=100)`；按 `total` 交叉校验，短页未取满继续翻页，触顶/未取满/阶段超时显式 warning 并提前退出；
   - 单组织任一分页异常 warning 后跳过该组织，不影响其他组织与主结果；
   - 组织仓库项交给既有 `_absorb` 并集去重，`/user/repos` 条目先入先得；`is_admin` 沿用 `permission.admin` 判定，缺失为 `False`。
3. 新增 `tests/mgmt/test_issue_7871_org_repo_backfill.py`：并集与优先级、组织发现降级、单组织降级、`/user/repos` 失败不降级、组织数/页数上限、复用 `/user` login、短页 + `total` 不一致继续翻页、未取满/页上限截断 warning、阶段超时降级、非成员组织不拉取、无权限 `is_admin=False`。

## 风险控制

- 仅用用户本人令牌拉取其加入的组织，不扩权。
- 组织阶段全量异常隔离，不阻断主链路，不写空覆盖既有缓存。
- 组织数/页数上限控制同步耗时与缓存膨胀。