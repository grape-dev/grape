# Task — Issue #4844

| # | 任务 | 状态 | 证据 |
|---|------|------|------|
| 1 | 作用域三态 + `authorize_cross_issue` 跨仓分支 | 完成 | `release_guard.py` / `git_repo_api.py` |
| 2 | 受控跨仓入口字段（comments create/update、issues create） | 完成 | `CommentBody` / `IssueCreateBody` |
| 3 | 平台服务端判定来源身份（source_repo/source_issue 校验） | 完成 | `_release_guard_cross_repo()` |
| 4 | 目标仓存在性探测 + fail-closed | 完成 | `authorize_cross_issue()` |
| 5 | 归并/转交建单来源链接回填（幂等） | 完成 | `_with_cross_repo_source()` |
| 6 | 拒绝语义细分（403 `CROSS_REPO_DENIED` / 409 保留） | 完成 | `_release_guard_reject()` + hint |
| 7 | 审计表 source/target repo_key（迁移 202611260012） | 完成 | `release_guard_cross_repo_columns.py` |
| 8 | 契约副本刷新 | 完成 | `src/api/frontend/shell/openapi.json` |
| 9 | 新增/更新测试 | 完成 | `tests/runtime/test_issue_4844_cross_repo_link.py`（21 用例） |
| 10 | 自审查（五轴）+ 门禁 | 完成 | pytest 相关套件 + check-arch + ruff |

## 待跟进（非阻塞）

- CLI 侧 `grape git-repo issues comments create --cross-link` 便利参数（本仓为服务端契约，CLI 仓库独立发布；
  当前 `--json` 已可直传 `cross_link`/`source_repo`/`source_issue`）。
- 基线既有 `202611260011` 同号、`org_repos.py` F821 等漂移项已在 PR 说明，需由对应负责人收敛。