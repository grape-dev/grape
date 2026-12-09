# Plan: Issue #6277

## 改动点

1. `src/domains/mgmt/user/db.py`
   - `get_managed_repos`：`full_name` 优先取存储列，缺失回退 `from_repo_key`。
   - 新增 `update_managed_repo_metadata`：按 `repo_key` 回写 `repo_owner/repo_name/full_name`。
2. `src/domains/mgmt/routes/repos.py`
   - 新增托管元数据刷新与 TTL 缓存；`list_managed_repos` 取数后、组装前三态前调用。
   - 刷新按 `repo_key` 的 provider 取用户 token，复用 `VcsApiClient.get_repo_info`。
3. 测试
   - 改名后进页刷新：mock 上游返回新名，断言列表与 DB 同步。
   - 上游失败：断言列表回退旧值且不抛错。

## 不做

- 不改 webhook / OAuth / 白名单 / 平台卡契约。
- 不做 `repo_key` 主键迁移（列表读路径不触发跨域迁移）。