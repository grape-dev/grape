# Plan: Issue #6036

## 方案

1. `worktree_guard` 新增安全暂存/提交原语：
   - `is_sensitive_commit_path`：判定 `.git-session/`、`.git-session-original-*`、
     `.grape/`、`.grape-sess-*.tok`、marker/lease/askpass，以及动态 GIT_DIR。
   - `ensure_workspace_git_excludes`：把上述模式写入 per-worktree `info/exclude`（幂等）。
   - `scan_staged_credentials`：读暂存 blob 扫 `tk_`、PAT、私钥、Basic Auth 等；
     扫描失败同样 fail-closed。
   - `stage_snapshot_paths` / `snapshot_commit`：add → 移出敏感路径 → 凭据扫描 → commit。
2. `repogit` 建树/复用路径同步 exclude：`_prepare_session_gitdir` 与会话 gitdir 同口径，
   `_exclude_marker_in_git` 覆盖 token/`.grape/`/askpass。
3. `agent.py` 与 `event_pipeline.py` 的 linked-repo 自动提交改走
   `stage_snapshot_paths`，阻断时记录 failed 且不 push。
4. 文档：`docs/issue-6036/readonly-gitdir-and-polluted-session.md` 固化受支持提交路径、
   `snapshot_commit` 用法与污染会话清理步骤。

## Risks
| Risk | Mitigation |
|---|---|
| exclude 过宽漏掉有效快照内容 | 仅排除运行时/凭据路径；正式文件不受影响，回归用例覆盖 |
| 凭据扫描误报阻断正常提交 | 只匹配高置信 token/凭据形态；扫描失败选择 fail-closed（安全优先） |
| 会话 gitdir `.grape/` 与仓库资产同名 | tracked 文件不受 info/exclude 影响；只影响未跟踪运行时文件 |