# Spec: Issue #5173 — 缺失但 locked 的 worktree 登记自愈（unlock → prune → 重放）

## 目标
worker 建树前置链路新增 `locked_missing` 自愈能力：目标目录已缺失、但 base 仓 worktree 登记仍存在且 `locked` 时，先留证、再仅对当前目标路径 `unlock`、再 `prune`、重放 `worktree add`，任务不再在建树第一步以 `WORKSPACE_WORKTREE_CONFLICT` 直接终态失败。

## 现状与根因
- 事件 seq=148262（task `t_c8b49e0720a4`）在 `issues/4506/pr-2385/coding` 上报 `fatal: ... is a missing but locked worktree`，exit_code=-1。
- `classify_worktree_target` 原只有 absent/legal/residual/conflict 四类：目录缺失时直接判 absent，不检查登记是否仍存在/locked。
- `git worktree prune` 按 git 语义不回收 locked 登记，仓内无任何 `git worktree unlock` 出口。
- `_is_already_exists_collision` 只匹配 `already exists`，`missing but locked worktree` 不进重放链，直接判失败。

## 范围
### In Scope
- `classify_worktree_target`：目录缺失 + 登记 locked → 新决策 `locked_missing`（沿用 registered/reason/gitdir 口径）。
- `prepare_worktree_target`：locked_missing 分支——留证日志 → `git worktree unlock <path>`（仅当前目标路径，幂等）→ `prune` → 放行重放 add。
- `_is_already_exists_collision` 合并覆盖 `already exists` 与 `missing but locked worktree`；`_recover_worktree_already_exists` 重放前对 locked 登记先 unlock 再 prune。
- 新增错误码 `WORKSPACE_WORKTREE_LOCKED`（与普通冲突区分），失败文案附人工恢复命令 `git worktree unlock <path> && git worktree prune`。
- 结构化日志 `workspace.worktree_target_locked_cleaned decision=locked_missing unlocked=<path> registered=…`。
- 新增单测：locked_missing 分类、unlock→prune→重放幂等、错误码区分。

### Out of Scope
- 不改 worktree 复用/基线闸门/归档淘汰等既有链路语义；不动 legal/conflict/residual 三类既有决策。
- 不改对外 API/枚举/Schema；不改服务端 mgmt/web 代码。
- worker 升级发布与灰度属部署环节（sre）。

## 验收标准
- [ ] 构造「目录已删 + 登记 locked」：任务自动 unlock/prune 后建树成功，不再出现普通冲突失败。
- [ ] 无法解锁（gitdir 只读等）：错误码为 `WORKSPACE_WORKTREE_LOCKED`，文案附人工恢复命令。
- [ ] 处置成功输出 `workspace.worktree_target_locked_cleaned decision=locked_missing ...` 结构化日志。
- [ ] 新增单测覆盖 locked_missing 分类与幂等重放；所有现有测试通过。