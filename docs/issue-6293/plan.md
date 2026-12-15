# Plan: Issue #6293 — worktree gitdir 只读处理增量

## 实现路径
1. **探测面命名 + 聚合**（`probe_git_write` / `probe_common_write`）
   - 保留 #5198 的 index.lock / refs / FETCH 临时探针；新增既有 `FETCH_HEAD`、
     `config.lock` 的 `O_APPEND` 试打开命名（不截断内容，文件不存在则跳过）。
   - 多写入面失败时聚合为 `surfaces=index.lock,refs,FETCH_HEAD,config.lock errno=EROFS (...)`
     （单一失败面仍返回单面名称，保持 #5198/#2245 断言口径）。

2. **迁移失败结构化**（`_relocate_gitdir_to_session`）
   - 新增 `_relocate_fail(code, error)`，所有失败分支带 `reason_code`
     （gitdir_pointer_missing / shared_gitdir_invalid / worktree_readonly /
     cannot_resolve_head / clone_shared_failed / session_head_mismatch /
     index_rebuild_failed / relocate_head_mismatch …）。

3. **复用就地重建**（`_rebuild_worktree_gitdir_in_place`）
   - `clone --shared --bare base session` + 显式 alternates + 复制 base tracking refs。
   - swap 前校验 HEAD 对象可达（不可达先追加旧 common objects 进 alternates 保留
     未推送提交）、update-ref / symbolic-ref rc、pinned HEAD。
   - swap 后任何失败回写原 `.git`（指针文件或改名的目录）；成功 reason_code 细分
     `rebuilt_head_preserved` / `rebuilt_head_from_base` 并带 head_source/head_sha/base_branch。

4. **结构化状态 + 日志**（`ensure_worktree_git_writable`）
   - 返回追加 `gitdir_mode` / `reason_code` / `degraded` / `head_source` / `head_sha`；
     `gitdir_status_for(wt)` 读取最近判定；`_log_gitdir_status` 按 key=value 落日志。
   - 迁移失败且 reason_code 属可重建集合、且上游传入 `base` 时触发就地重建；
     只读原因（worktree_readonly）不白跑 rebuild。

5. **只读基线跳过 fetch**（`ensure_repo_base`）
   - base 为既有 git 目录且 `probe_path_writable(base)` 失败 → 直接复用为只读对象源。

6. **会话上下文注入**（`inject_git_write_context`）
   - 注入 `GRAPE_GIT_DIR_MODE` 与只读 `GRAPE_GIT_READONLY_REASON_CODE`。

## 影响面（机械检索）
- `src/domains/runtime/engine/repogit.py`：探测/迁移/建树/会话上下文。
- `tests/runtime/test_issue_2245_git_writable.py`：native 状态断言改为子集（新增结构化字段）。
- `tests/runtime/test_issue_6293_gitdir_readonly.py`：新增只读判定/聚合/重建/reason_code 覆盖。

## 验证
- `python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py
  tests/runtime/test_issue_2245_git_writable.py tests/runtime/test_issue_6293_gitdir_readonly.py -q`
- `python3 -m pytest tests/runtime/test_issue_5198_gitdir_signal_fallback.py
  tests/runtime/test_issue_5284_session_gitdir_alternates.py tests/runtime/test_issue_6014_preset_gitdir.py
  tests/runtime/test_issue_4972_gitdir_lease.py -q`
- `make lint`、`python3 scripts/check-arch.py`（R5/R6/R7/R8）。