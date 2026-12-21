# Spec: Issue #6549 — 预置 worktree core.askpass 以支持自动鉴权 push

> 目标分支：weekly-mys | 类型 bug

## Objective

linked worktree 仅注入 `BOT_GITCODE_TOKEN` 时，`git push` 能自动读到凭据，不再报
`could not read Username`。

## Scope

### In Scope

- worktree 初始化时把 `core.askpass` 指向共享 git 目录内的 askpass 脚本。
- 脚本只从环境变量读用户名与 token，不落盘、不进命令行、不入日志。
- 脚本写到 worktree 的 common git dir，一份服务该仓所有工位；
  不用 per-worktree 配置，避免 common `core.bare=true` 重新作用到 linked worktree。
- 写入后回读校验，缺失/不匹配显式告警，不把失败拖到 push 时。

### Out of Scope

- 不改 clone 阶段 `http.extraheader` 的内联鉴权方式。
- 不改分支守卫、凭据来源选择与 token 刷新口径。

## Acceptance Criteria

- [x] linked worktree 初始化后本地 `core.askpass` 指向脚本且脚本可执行。
- [x] 脚本位于 common git dir，仅凭 `BOT_GITCODE_TOKEN` 即可回显凭据。
- [x] 写入失败或回读不匹配时显式告警并返回空路径。
- [x] 回归测试通过。