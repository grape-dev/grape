# Issue #6148 Spec — coding worktree git 元数据目录只读导致 git 写链路失败

## 目标

coding 场景 worktree 的 git 元数据目录（`.../codebase/worktrees/coding`）在会话沙箱内只读
挂载时，`add/commit/config/checkout/push` 在默认会话权限下直接可用，无需逐条申请
`danger-full-access`。

## 现状

- worktree 的 `.git` 指向共享基线卷内的 `codebase/worktrees/coding`。
- 首次任务新建 worktree 时，`#6014` 的按位置迁移只在**复用**路径执行；新建任务保持
  native admin gitdir，会话启动仅做进程内 errno 探测。
- 进程探测（服务端挂载命名空间/uid）可能报可写，而会话沙箱把共享 `codebase` 卷只读挂载
  → `index.lock` / `config.lock` 创建失败（`Read-only file system`）。
- 现有 `#5176` workspace-local gitdir 开关默认关闭（跟随 `GRAPE_AGENT_SANDBOX`），无法覆盖该形态。

## 期望

1. 写型会话（coding/sre）会话启动时，若 gitdir 仍位于共享 `codebase` 且进程探测可写，
   按位置把 gitdir 迁到工作区内 `.git-session`（对象库经 alternates 共享，不复制对象）。
2. 进程探测已判只读时保持既有单次迁移/降级路径，不重复迁移尝试。
3. qa 等只读校验型会话不受影响（不迁入工作区）。
4. 基线保持只读、并发隔离不破坏；`GRAPE_PRESET_GITDIR_SESSION=0` 可回滚。

## 验收

- [x] 新建 coding worktree 在会话启动后 gitdir 迁出共享 codebase；
- [x] `git config/add/commit/checkout/push` 在迁移后的会话 gitdir 真实可用；
- [x] qa worktree 不迁移；回滚 flag 生效；
- [x] 现有回归（6014/2245/4972/5176/5198/5284/5492/repogit/3482）通过。