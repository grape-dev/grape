# Issue #7954 — GitLab list_prs state 方言归一化与 open MR 预检降级

## 目标
修复 GitLab 方言下 `list_prs(state="open")` 直接拼接 `state=open` 导致
`/merge_requests` 返回 HTTP 400 的缺陷，使 GitLab 仓库 Issue 完成后可正常派发进入 coding。

## 现状
- `VcsApiClient.list_prs()` 的 GitLab 分支把调用方传入的 `state=open` 直接拼进
  `/projects/{owner}%2F{repo}/merge_requests`；GitLab API v4 仅接受
  `opened/closed/locked/merged/all`，返回 400。
- 派发前 open MR 预检 `resolve_issue_open_pr_base()` 传入 `state="open"`，失败被归为
  `ERROR_VCS`，最终报 `target_base_sha_unresolved: ... error=vcs_error` 阻断 coding 派发。

## 期望行为
- GitLab 分支 `list_prs` 对 `state` 做方言归一化：`open → opened`，
  `all/closed/merged/locked` 原样透传；其他平台行为不变。
- open MR 预检失败保留为「预检不可用」并继续分支 tip / 既有快照解析，不直接归为
  `ERROR_VCS` 阻断整条派发，并在日志中给出真实失败原因。
- 未声明目标分支（`target_branch_unresolved`）保持该错误码，不被误归类为
  `no_associated_pr` / `vcs_error`。

## 验收标准
- [x] GitLab `list_prs(state="open")` 请求 URL 为 `state=opened`。
- [x] 其他平台 `state` 传参与既有行为不变。
- [x] GitLab 无 open MR、未显式配置 target_branch 时派发闸放行，不再产生 `vcs_error`。
- [x] open MR 预检失败不阻断分支 tip 解析，真实失败原因可追溯。
- [x] 单测覆盖上述路径。
