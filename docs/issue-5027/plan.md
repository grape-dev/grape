# Plan: Issue #5027 — stash Git 上下文统一与隔离

## 改动模块

- `src/domains/runtime/engine/repogit.py`
- `tests/runtime/test_issue_5027_stash_git_context.py`（新增）

## 设计

### 1. Git 上下文单一出口

新增 `resolve_git_context(wt_dir)`：由同一份解析结果派生 gitdir / common dir /
worktree / `git rev-parse --git-path refs/stash`，并标注：

- `mode`：session / linked / native / missing
- `stash_shared`：`refs/stash` 是否落在本工作区之外的共享 common
- `stash_writable` / `stash_reason`
- `other_worktrees`：共享 common 的其它工作区（排除主工作区/joint own）

所有 stash 判定只消费该出口，保证 push/list/show/pop 同源。

### 2. 隔离共享 stash

`ensure_worktree_git_writable` 在 **gitdir 可写**、但 `stash_shared` 且存在其它
worktree 时，复用 `_relocate_gitdir_to_session` 迁移到 `<wt>/.git-session`
（`clone --shared` 共享对象，不复制对象库）。迁移后 `refs/stash` 落在会话
gitdir，四个子命令同源且与他工作区不串台。

- 迁移时 `core.hooksPath` 指回 common 的 hooks，保留 branch guard 等预置钩子。
- 迁移前先探测会话 `refs` / `logs/refs` 可写，失败则不改写 `.git` 指针。

### 3. fail-closed

stash 元数据不可写或隔离迁移失败：

- 保持 `writable=true`（commit/push 仍可用）但标注 `stash_disabled` /
  `stash_reason` / `hint`；
- 不清空、不迁移工作区；
- 注入 `GRAPE_GIT_STASH_DISABLED=true` + prompt 提示改用
  `grape git diff > /tmp/wip.patch` 保存。

只读 gitdir 分支同样标注 stash 禁用。

## 决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 共享 refs/stash | 迁移到会话独立 gitdir 隔离 | git 不提供 per-worktree `refs/stash`，隔离是唯一不丢改动的方案 |
| 不可写处理 | fail-closed 禁用 stash + 降级路径 | 避免「先清空再失败」 |
| 对象库 | `clone --shared` alternates | 不复制对象，成本可控 |