# Plan: Issue #6036

## 方案

1. `worktree_guard` 新增安全暂存/提交原语：
   - `is_sensitive_commit_path`：判定 `.git-session/`、`.git-session-original-*`、
     `.grape/`、`.grape-sess-*.tok`、marker/lease/askpass，以及动态 GIT_DIR。
   - `ensure_workspace_git_excludes`：把上述模式写入 per-worktree `info/exclude`（幂等）。
   - `scan_staged_credentials`：用 `_run_git(binary=True)` 读暂存 blob，按字节分块
     覆盖整个 blob（不截断、不跳过 NUL），扫 `tk_`、PAT、私钥、Basic Auth 等；
     命中、读取失败或超出硬上限均 fail-closed。
   - `stage_snapshot_paths` / `snapshot_commit`：add → 移出敏感路径 → 凭据扫描 → commit。
2. `repogit` 建树/复用路径同步 exclude：`_prepare_session_gitdir` 与会话 gitdir 同口径，
   `_exclude_marker_in_git` 覆盖 token/`.grape/`/askpass；三处 exclude 登记共用
   `append_exclude_patterns`，避免「读-补-追加」逻辑分叉。
3. `agent.py` 与 `event_pipeline.py` 的 linked-repo 自动提交改走
   `stage_snapshot_paths`，阻断时记录 failed 且不 push。
4. 文档：`docs/issue-6036/readonly-gitdir-and-polluted-session.md` 固化受支持提交路径、
   `snapshot_commit` 用法与污染会话清理步骤。

## Risks
| Risk | Mitigation |
|---|---|
| exclude 过宽漏掉有效快照内容 | 仅排除运行时/凭据路径；正式文件不受影响，回归用例覆盖 |
| 凭据扫描误报阻断正常提交 | 只匹配高置信 token/凭据形态；扫描失败选择 fail-closed（安全优先） |
| 会话 gitdir `.grape/` 与仓库资产同名 | `info/exclude` 只作用于未跟踪文件；`stage_snapshot_paths` 另外显式把 `.grape/` 下**非 docs/skills 的 tracked 改动**移出暂存区（本仓 tracked `.grape/` 仅 docs/skills，资产不受影响） |
| 超大/UTF-16/二进制 blob 漏扫 | 按字节分块覆盖全量并额外扫描去 NUL 字节流；超 64MiB 无法保证全量 → 阻断提交 |

## 范围说明
- `org_context_repo._commit_content_branch` 仍是 `add -A → commit → push`，但它在
  `grape-org` 专用内容工作副本上运行（只承载组织内容，不混入任务代码/gitdir/token），
  与本 Issue 的任务 worktree 快照不是同一风险面，保持现状不改，避免改变组织内容语义。
