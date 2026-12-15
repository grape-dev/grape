# 只读 gitdir → 迁移或克隆 → 显式 lease 推送（降级路径）

Issue #4972 固化的可复现降级路径。适用于 coding 预设/复用 worktree 的 git 元数据目录
（`index.lock`、`FETCH_HEAD`、`objects`、`refs`）位于只读挂载，而工作区文件可写的场景。

## 0. 判定

> 适用范围：本节描述 **#2245 默认路径**（仅按 errno 实写探测判定，`prefer_session=False`）。
> 预置/复用 worktree 的 gitdir 位于共享 `codebase` 时走 §1.1 的**按位置触发**路径，
> 不依赖本节探测结果（进程可写但会话沙箱只读的误判场景由 §1.1 兜底）。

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
- 新建 worktree（Issue #6148）：创建时仍走 native admin dir，但**会话启动入口**
  （`inject_git_write_context`）会对写型会话（coding/sre）再判一次——若 gitdir 仍在共享
  `codebase` 且进程写探测报告可写（沙箱只读挂载的误判形态），提前迁到 `<wt>/.git-session`，
  使首次任务即可写；探测已判只读时保持既有单次迁移/降级路径，qa 等只读校验型会话不迁移。
- **迁移失败可观测**（#6014 复审）：迁移失败不再只写日志——`ensure_worktree_git_writable`
  在 status 透出 `preset_gitdir_relocation_failed` / `preset_gitdir_relocation_error` 与
  降级 hint；复用入口把失败原因写入工作区标记，`inject_git_write_context` 据此注入
  `GRAPE_GIT_PRESET_RELOCATE_FAILED=true` / `GRAPE_GIT_PRESET_RELOCATE_ERROR=<reason>`
  并追加会话提示（进程探测可写也会提示会话侧仍可能 Read-only），随后回落到既有探测/降级。

#### 1.1.1 复验记录（#6014）

| 仓库 | 复验方式 | 结论 |
|------|----------|------|
| 本仓（`grape-dev/grape`）单测 | `tests/runtime/test_issue_6014_preset_gitdir.py`（复用迁移、失败分支、preserved refs 同步） | 通过 |
| `CloudDeveloperDepartment/job-environment` | 需人工复验 | 待补：预置 worktree 复用后 `fetch/commit` 是否仍 Read-only |
| `u014005316/campus` | 需人工复验 | 待补：同上 |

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
## 5. 快照/自动提交的敏感路径（Issue #6036）

会话 gitdir 建/复用时，`info/exclude` 同时登记 `.git-session/`、`.grape/`、
`.grape-sess-*.tok`、工作区 marker/lease/askpass，避免 `git add -A` 把 gitdir 对象与
会话凭据写入分支历史。服务端自动提交统一走 `worktree_guard.snapshot_commit`，凭据扫描
命中或扫描失败即 fail-closed 中止；清理步骤见
`docs/issue-6036/readonly-gitdir-and-polluted-session.md`。
