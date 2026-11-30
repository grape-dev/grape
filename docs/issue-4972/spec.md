# Spec: Issue #4972 — coding 预置/复用 worktree 的 gitdir 只读与 push lease 基线不一致

## 目标

- coding 场景**预设/复用**的 worktree 内可直接执行标准 `grape git add/commit/fetch/push`，
  不再因 gitdir 位于只读挂载而报 `Read-only file system`。
- `grape git push --force-with-lease`（不带显式 sha）的 lease 基线以**真实远端 ref** 为准，
  不再因平台镜像的 remote-tracking ref 陈旧而误报 `stale info`；无法对齐时给出显式用法。

## 现状 / 根因

- 工作区文件可写，但 git 元数据目录（`worktrees/<agent>/index.lock`、`FETCH_HEAD`）位于
  只读挂载：`git commit` 报 `Unable to create .../index.lock: Read-only file system`，
  `git fetch` 报 `cannot open .../FETCH_HEAD: Read-only file system`。
- 预置 worktree 的 `.git` 既可能是 linked worktree 的**指针文件**（指向只读 admin gitdir），
  也可能是独立克隆/预置的 **`.git` 目录**；旧迁移逻辑只覆盖指针文件形态。
- 平台镜像的 `refs/remotes/origin/<branch>` 与真实远端 head 不一致，git 的
  `--force-with-lease` 拿陈旧本地 ref 当租约基线 → `stale info`，必须显式
  `--force-with-lease=refs/heads/<branch>:<sha>`。

## 方案

1. **入口收敛**：预设/复用 worktree 的写权限自检统一走
   `repogit.ensure_worktree_git_writable`（建树、恢复、复用三入口已收敛）；会话启动
   `inject_git_write_context` 复用同一判定，只读/缺失/拒绝降级语义互斥。
2. **只读迁移**：`_relocate_gitdir_to_session` 迁移到会话可写 `<wt>/.git-session`
   （`git clone --shared` + alternates，不复制对象库）。新增 `.git` 目录形态：
   clone 前把只读 `.git` 目录整体改名留存（不删除），再写指针文件；任一步失败回滚改名
   与指针，全程只 `reset --mixed` 重建索引，不触碰工作区文件。`.git` 目录位于不可改名
   只读挂载时返回明确降级原因与降级路径。
3. **lease 基线**：`branch_guard.reconcile_remote_tracking_ref` 用真实远端查询
   （与 `resolve_remote_head` / `preflight_push` 同口径）对齐本地
   `refs/remotes/origin/<branch>`；无法对齐时通过 `explicit_lease_hint` 指引
   `--force-with-lease=refs/heads/<branch>:<sha>`。会话启动时执行该对齐。
4. **文档**：`docs/issue-4972/degradation-path.md` 固化「只读 gitdir → 迁移或克隆 →
   显式 lease 推送」降级路径。

## 影响模块

| 模块 | 改动 |
|------|------|
| `src/domains/runtime/engine/repogit.py` | `.git` 目录形态迁移、只读提示统一、会话 lease 对齐 |
| `src/domains/runtime/engine/branch_guard.py` | `reconcile_remote_tracking_ref` / `explicit_lease_hint` |
| `src/domains/runtime/engine/worktree_guard.py` | `readonly_gitdir_degradation_hint` 统一告警口径 |
| `tests/runtime/test_issue_4972_gitdir_lease.py` | 迁移/降级/lease 对齐测试 |

## 验收

- [ ] 预置 worktree 内 `grape git add/commit` 不再出现 `Read-only file system`
      （自动迁移，或明确只读降级可复现）。
- [ ] 预置 worktree 内 `grape git fetch` 可正常写 `FETCH_HEAD`。
- [ ] `grape git push --force-with-lease` 不再误报 stale info，或错误信息给出显式 lease 用法。
- [ ] 只读迁移（指针文件 + `.git` 目录两形态）与迁移失败降级两路径有测试覆盖。
- [ ] 现有测试全部通过。