# Issue #5198 — 实现方案

## 改动点

### 1. 写探针覆盖真实 git 写路径（`src/domains/runtime/engine/repogit.py`）

- `probe_git_write(gitdir)` 在 `index.lock` 之外追加：
  - `refs/` 目录临时文件（ref 更新的落点，目录存在时探测）；
  - `FETCH_HEAD` 同目录临时文件（fetch 的落点）。
- 新增 `_probe_git_write_errno(probe)`：实写一次并按 errno 码归类只读原因
  （`EROFS/EACCES/EPERM`），非只读 IO 错误同样判失败并保留 strerror。
- 任一探针失败即判不可写，避免「admin gitdir 可写、refs/FETCH_HEAD 只读」漏判。

### 2. 只读场景任务私有可写 clone 兜底

- 新增 `delivery_clone_dir_for(wt_dir)`：落点为 worktree 同父级 `<wt>-delivery-clone`
  （避免嵌套目录污染 `git status`）。
- 新增 `create_task_private_clone(...)`：
  - 优先 `git clone --shared <本地 bare 基线>`（无网络、对象共享、零凭据暴露）；
  - 本地基线不可用时回落远端 `clone_url_for()` + `_run_git(token=...)` 凭据注入；
  - 克隆后 `origin` 指回真实远端 URL，后续 `grape git push` 复用既有凭据注入；
  - 检出/重建目标分支，克隆目录与 `.git` 均实写探测，不可写则 fail-closed 返回原因。
- `inject_git_write_context()` 只读分支：注入 `GRAPE_GIT_WRITABLE=false` /
  `GRAPE_GIT_READONLY=true`，并尝试创建私有 clone；成功时注入
  `GRAPE_GIT_DELIVERY_CLONE` 与 prompt 提示，失败只记录原因不掩盖只读结论。

### 3. 信号清理

- 每轮注入前清空 `GRAPE_GIT_DELIVERY_CLONE*`，避免上一轮残留误导前置检查。

## 测试

新增 `tests/runtime/test_issue_5198_gitdir_signal_fallback.py`：

- `refs/` 只读而 `index.lock` 可写时仍判不可写；
- 「工作区可写 + gitdir 只读」错配：就地迁移后 `GRAPE_GIT_WRITABLE=true` 且 add/commit 可用；
- 迁移失败：`GRAPE_GIT_WRITABLE=false` + `GRAPE_GIT_READONLY=true`，并自动提供可写私有 clone；
- 私有 clone 可复用，不重建丢内容。