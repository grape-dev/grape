# Spec: Issue #5027 — 共享 worktree 中 `grape git stash` 记录不可见/被串台取走

> Target Branch: weekly-mys | Type: bug/P1

## 背景

coding 在平台预置的 worktree 中执行 `grape git stash push` 时回显
`Saved working directory...` 且工作区被清空，但 `stash list/show` 看不到本次记录，
只能通过 `fsck --unreachable` 找回 WIP commit。

## 根因

- `refs/stash` 是**仓库级**引用：linked worktree 共享 common dir 的
  `refs/stash`，所有 issue worktree 互相可见。
- 当多个 coding 工作区共享该引用时，其它工作区的并发 `stash pop` 会取走并删除
  本工作区刚 push 的顶层记录，表现为「保存成功 → 记录消失 → 工作区已清空」。

## 目标 / 验收

- [x] push 后 `stash list` 首条为本次记录，`stash show -p` 内容与改动一致。
- [x] `stash pop` 完整恢复工作区改动。
- [x] 多 worktree 交替 stash 不串台（每条记录归属本工作区）。
- [x] stash 元数据不可写时 fail-closed：不清空工作区、给出降级路径。
- [x] 回归测试覆盖「多 worktree：push→list→show→pop」；现有测试通过。

## 范围外

- 不改 git 二进制、不新增 stash 语法。