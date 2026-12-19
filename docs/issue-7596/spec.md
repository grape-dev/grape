# Issue #7596 — 幽灵仓库标识触发 repo_archive 误观测

## 目标
非法仓库身份（保留 API 词/畸形段）在出站前返回 400；`repo_archive` 观测与审计只对结构合法
`repo_key` 生效，消除 `gitcode:pulls/get` 的归档审计污染与 WARNING 噪声。

## 范围
- `src/kernel/repo_key.py`：`validate_owner_repo` 新增 owner 保留词判据与错误码。
- `src/api/git_repo_api.py`：`_repo_identity_error_detail` 渲染新错误码（路由不变）。
- `src/domains/runtime/engine/repo_archive_watch.py`：`observe_repo_archived` 入口结构门控。
- 回归测试：保留词拒绝、幽灵路径 400 且零上游请求、pulls 路由参数绑定、观测门控。

## 判据
- owner 保留词：`repos/issues/pulls/api/v5/user/orgs/search/commits/branches/milestones/projects`
  仅校验 owner 段，不校验 repo 段。
- 观测门控复用 `validate_owner_repo`，非法 ident 经去重后仅 `log.debug`，不写审计/不发 WARNING。

## 验收
- 保留词 owner 返回 `REPO_IDENTITY_RESERVED_WORD`（400）；合法 owner/repo 与 GitLab 多级命名空间零回归。
- `GET /api/git-repo/pulls/get` → 400，上游 `_vcs_req` 零调用。
- `observe_repo_archived("gitcode:pulls/get")` → `emitted=False`，无审计/WARNING。
- 既有 `test_issue_6045_repo_archive_watch.py` 全绿。