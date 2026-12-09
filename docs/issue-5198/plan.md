# Issue #5198 — 实现方案

## 改动点

### 1. 写探针覆盖真实 git 写路径（`src/domains/runtime/engine/repogit.py`）

- `probe_git_write(gitdir)` 在 `index.lock` 之外追加：
  - `refs/heads/` 目录临时文件（ref 更新的落点；探针不落 refs/ 根，避免遗留文件被
    当作 broken ref）；
  - `FETCH_HEAD` 同目录临时文件（fetch 的落点）。
- 新增公共 `_write_probe(probe, classify_errno, readonly_only)`：
  `probe_path_writable` / `_probe_git_write_errno` / `_probe_dir_ro_errno_reason`
  三处探测收敛到同一实写实现，只读原因按 errno 码归类（`EROFS/EACCES/EPERM`），
  非只读 IO 错误同样判失败并保留 strerror。
- 任一探针失败即判不可写，避免「admin gitdir 可写、refs/FETCH_HEAD 只读」漏判。

### 2. 只读场景任务私有可写 clone 兜底

- 新增 `delivery_clone_dir_for(wt_dir)`：落点为 worktree 同父级 `<wt>-delivery-clone`
  （避免嵌套目录污染 `git status`）。
- 新增 `create_task_private_clone(...)`：
  - 优先 `git clone --shared <本地 bare 基线>`（无网络、对象共享、零凭据暴露）；
  - 本地基线不可用时回落远端 `clone_url_for()` + `_run_git(token=...)` 凭据注入；
  - 克隆（含复用）后由 `_ensure_delivery_origin` 把 `origin` 指回真实远端 URL，
    `set-url` 非零退出/URL 不可解析即 fail-closed（新建 clone 清理，复用 clone 返回
    `ok=False`），不交付 push 必失败的半可用态；
  - 检出/重建目标分支收敛为 `_checkout_delivery_branch`；克隆目录与 `.git` 均实写
    探测，不可写则 fail-closed 返回原因。
- `inject_git_write_context()` 只读分支：注入 `GRAPE_GIT_WRITABLE=false` /
  `GRAPE_GIT_READONLY=true`，并尝试创建私有 clone；成功时注入
  `GRAPE_GIT_DELIVERY_CLONE` 与 prompt 提示，失败只记录原因不掩盖只读结论。

### 3. 信号清理

- 每轮注入前清空 `GRAPE_GIT_DELIVERY_CLONE*`，避免上一轮残留误导前置检查。

## 测试

新增 `tests/runtime/test_issue_5198_gitdir_signal_fallback.py`：

- `refs/` 只读而 `index.lock` 可写时仍判不可写；
- 仅 `FETCH_HEAD` 只读（index/refs 可写）时仍判不可写；
- 「工作区可写 + gitdir 只读」错配：就地迁移后 `GRAPE_GIT_WRITABLE=true` 且 add/commit 可用；
- 迁移失败：`GRAPE_GIT_WRITABLE=false` + `GRAPE_GIT_READONLY=true`，并自动提供可写私有 clone；
- 私有 clone 可复用且复用路径修复失效 origin，不重建丢内容；
- set-url 失败 fail-closed（清理新建 clone，不返回 ok=True）；
- 交付 clone 的真实远端 push 回归（origin 已指回远端，push 后远端存在 PR head 分支）。