# Spec: Issue #6224 — repo_base 基线仓库规模透出与超时归因

> 复用 #6165/#5006/#6100 已实现结论，仅补差异；目标分支 `weekly-mys`。

## Objective

基线 fetch/clone 成功/超时事件日志透出目标仓库规模（字节）；在保持
`GIT_FETCH_TIMEOUT` 错误码不变的前提下，按仓库体积/拉取进度区分「大仓慢」与
「网络慢」并给出可操作提示。

## In Scope

- `ensure_repo_base` 的 start/done/fail 事件日志新增 `repo_bytes`。
- 超时失败新增 `timeout_attribution`（`large_repo` / `network` / `unknown`）、
  `fetch_bytes`、`hint`。
- 阈值默认 256 MiB，支持 `GRAPE_GIT_LARGE_REPO_BYTES` 覆盖。

## Out of Scope

- 不改已实现的超时可配置（`GRAPE_GIT_CLONE_TIMEOUT`，默认 120s）与凭据归因。
> 默认值已于后续变更上调为 600s（单一事实源：`src/kernel/git_limits.py`，登记见 `docs/issue-6499/pending-values.md`）；本段保留原始取值作为历史口径。
- 不改 qa-cli runbook（技能文档仓）。
- 不做运行时部署验证。

## Acceptance Criteria

- [x] 成功/超时事件日志含 `repo_bytes`。
- [x] 超时错误码仍为 `GIT_FETCH_TIMEOUT`，并区分大仓慢/网络慢。
- [x] 大仓提示含超时上调/浅克隆/缓存复用；网络提示含连通性排查。
- [x] 既有超时/凭据归因用例保持全绿，新分支有测试覆盖。
