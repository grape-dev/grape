# 只读 gitdir → 迁移或克隆 → 显式 lease 推送（降级路径）

Issue #4972 固化的可复现降级路径。适用于 coding 预设/复用 worktree 的 git 元数据目录
（`index.lock`、`FETCH_HEAD`、`objects`、`refs`）位于只读挂载，而工作区文件可写的场景。

## 0. 判定

- 自动判定入口：`repogit.ensure_worktree_git_writable(repo_key, wt_dir)`。
- 只读判据为 errno（`EROFS` / `EACCES` / `EPERM`）实写探测，**不依据 git stderr 文案**；
  同时探测目标 gitdir 与共享 common dir（linked worktree 的 objects/refs 可能单独只读）。
- 会话侧：`inject_git_write_context` 注入 `GRAPE_GIT_WRITABLE=false` /
  `GRAPE_GIT_READONLY=true` / `GRAPE_GIT_READONLY_REASON`，并在上下文给出降级路径。

## 1. 自动迁移到会话可写 gitdir（首选）

- `.git` 为指针文件（linked worktree 指向只读 admin gitdir）：
  `git clone --shared --bare <common> <wt>/.git-session`，对象库经 alternates 共享，
  **不复制对象库**；同步 `refs/heads/<branch>` 与 HEAD 到原提交，把 `.git` 指针切到
  `.git-session`，再 `git reset --mixed HEAD` 重建索引，工作区文件不动。
- `.git` 为目录（独立克隆/预置形态）：clone 前把只读 `.git` 目录整体改名留存在
  `<wt>/.git-session-original-<stamp>`（**不删除**），再写 `.git` 指针文件；失败回滚改名
  与指针。alternates 指向改名后的对象库，保证 clone 后对象仍可达。
- 迁移成功后 `git config/add/commit/fetch/push` 均可写，`FETCH_HEAD` 可落盘。

### 1.1 预置 worktree 的 gitdir 位于共享 codebase（Issue #6014）

bare mirror 的 linked worktree admin dir 默认落在 `.../codebase/worktrees/<agent>`，
即**共享基线卷内**。预置会话可能把整个 `codebase` 只读挂载，而运行时进程内的
errno 写探测（同 uid/挂载命名空间）仍可能看见可写，仅凭探测会漏判，会话内
`FETCH_HEAD`/`index.lock` 依旧报 `Read-only file system`。

- 修复：**复用预置 worktree** 时，若 gitdir 位于共享 `codebase` 内，主动迁到工作区内
  的会话 gitdir（`<wt>/.git-session`），不依赖进程内写探测；`GRAPE_PRESET_GITDIR_SESSION=0`
  可回滚。
- 时机：迁移放在分叉自愈（`refs/grape-preserved/*` 落盘）**之后**，并把 preserved refs
  一并同步进会话 gitdir；自愈失败（fail-closed 阻断）时不迁移，保持原树不动。
- 新建 worktree 仍走 native admin dir（创建时可写），下一次复用即迁出共享卷。

## 2. 迁移不可用 → 受控可写目录克隆

当 `.git` 目录位于**不可改名**的只读挂载、或工作区本身只读时，自动迁移会返回明确原因
（`worktree .git directory is on a read-only mount and cannot be replaced` /
`worktree is read-only`）。此时：

```bash
# 在受控可写目录克隆，不覆盖原只读工作区
git clone https://<host>/<owner>/<repo>.git /tmp/issue-<n>-work
cd /tmp/issue-<n>-work
git checkout feat/issue-<n>
# 将原工作区的实现改动带过来后提交
git fetch origin <base> && git rebase origin/<base>
git push origin HEAD:refs/heads/feat/issue-<n>
```

## 3. 推送 lease 基线（`stale info` 兜底）

平台镜像的 `refs/remotes/origin/<branch>` 可能与真实远端不一致。会话启动时
`branch_guard.reconcile_remote_tracking_ref` 会查询真实远端 head 并对齐本地
remote-tracking ref，使不带 sha 的 `--force-with-lease` 正常通过。

无法对齐（远端不可达 / 写入失败）时，错误信息给出显式 lease 用法：

```bash
git push --force-with-lease=refs/heads/feat/issue-<n>:<remote-sha> origin HEAD
```

- `<remote-sha>` 取真实远端 head：`git ls-remote origin refs/heads/feat/issue-<n>`。
- 不要用本地陈旧的 `origin/feat/issue-<n>` 作为 lease 基线。

## 4. 验收对照

| 场景 | 命令 | 期望 |
|------|------|------|
| 预置 worktree 提交 | `git add/commit` | 无 `Read-only file system` |
| 预置 worktree 拉取 | `git fetch` | `FETCH_HEAD` 可写 |
| 普通 lease 推送 | `git push --force-with-lease` | 不误报 `stale info` |
| lease 无法对齐 | 同上 | 提示显式 `refs/heads/<branch>:<sha>` 用法 |