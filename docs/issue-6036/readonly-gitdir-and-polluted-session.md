# 只读 gitdir 受支持提交路径与污染会话清理

Issue #6036 固化。适用于 task worktree 的 git 元数据目录位于只读挂载、或工作区曾被
自建 gitdir/快照提交污染的场景。

## 1. 识别

- `grape git add/commit` 报 `Unable to create index.lock: Read-only file system`
  → gitdir 只读，按第 2 节走受支持路径。
- `grape git status` 出现 `.git-session/`、`.grape/`、`.grape-sess-*.tok`
  或分支历史出现大量 `init`/checkpoint 提交 → 工作区已被污染，按第 4 节清理。

## 2. 受支持提交路径（不要自建可写 gitdir）

1. **首选：平台自动迁移**。`repogit.ensure_worktree_git_writable` 会探测目标 gitdir
   与共享 common dir 的写权限（errno `EROFS/EACCES/EPERM` 实写探测），只读时自动迁移到
   工作区内的会话 gitdir `<wt>/.git-session`（`clone --shared` + alternates 共享对象库）。
   迁移后直接用 `grape git config/add/commit/push`，**不要**再手工 `git init` 或另建
   `.git` 目录。
2. 会话 gitdir 已由平台登记 `info/exclude`：`.git-session/`、
   `.git-session-original-*/`、`.grape/`、`.grape-sess-*.tok`、工作区 marker/lease/
   askpass 均不会进入 `git add -A`。
3. **迁移不可用 → 受控可写目录克隆**（详见
   `docs/issue-4972/degradation-path.md`）：把工作区改动带到受控可写目录后提交，最后
   `git push origin HEAD:refs/heads/feat/issue-<n>`。禁止在只读检出目录内 `git init`
   或手工拼装 gitdir。

## 3. 快照/检查点提交的正确用法（服务端）

服务端自动提交/快照必须走 `worktree_guard.snapshot_commit`（或先
`stage_snapshot_paths` 再自行 commit）：

```python
from src.domains.runtime.engine import worktree_guard as wg

res = wg.snapshot_commit(wt_dir, "checkpoint: ...", session_token=tok)
if not res["ok"]:
    # res["reason"] ∈ {credential_detected, credential_scan_failed, git_add_failed, ...}
    # 必须中止并告警，禁止继续 commit/push
    raise RuntimeError(f"snapshot commit blocked: {res['reason']} {res.get('hits')}")
```

行为：
- 先写 `info/exclude`，再 `git add -A`，随后把敏感路径移出暂存区；
- 扫描剩余暂存 blob，命中 `tk_`、GitHub/GitLab PAT、私钥、Basic Auth、含字面量密码的
  赋值即 `credential_detected`；扫描本身失败即 `credential_scan_failed`；
- 任一失败都 fail-closed：不产生提交、不 push，保留暂存现场供人工清理。

## 4. 已被污染会话的清理

```bash
# 1) 先保住现场（token 文件可能已被删除，但对象库仍可能有）
grape git show HEAD:.grape-sess-<id>.tok > /tmp/recovered.tok   # 若文件在该提交中
grape git fsck --lost-found                                    # 其它 dangling blob
grape git cat-file -p <blob-sha> > /tmp/recovered.tok

# 2) 找回被误删/覆盖的业务改动（在清理提交前）
grape git log --oneline --all -- <path>

# 3) 生成干净分支后再推送，避免把污染提交带上远端
grape git checkout -B feat/issue-<n> origin/<base>
grape git checkout <worktree-or-patch> -- <业务文件>   # 或用 apply patch 重放
grape git push origin feat/issue-<n>

# 4) 若污染提交已推送：force-push 干净分支
grape git push --force-with-lease origin HEAD:refs/heads/feat/issue-<n>
```

- 恢复出的 token 只用于排查，**不要**写回工作区/提交；若 token 已进入远端历史，
  立即吊销并轮换会话凭据。
- 清理后重新触发任务，平台建/复用 worktree 时会重新登记 `info/exclude`。
- 禁止 `git filter-repo` 重写全历史作为常规清理手段；仅在确认污染范围后由人工评估。
