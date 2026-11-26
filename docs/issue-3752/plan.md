# Plan：Issue #3752 实现方案

## 方案概述

在 `repogit`（工作区/建树唯一实现）新增**会话 CWD ↔ 目标仓归属判定**，并把判定结果
作为开工前守卫与 env/prompt 注入的唯一来源；两条执行入口（worker `_execute_task_impl`、
direct `_execute_agent_inner`）改为「cwd 由目标仓派生 → 建树 → cwd 收敛到 worktree →
归属守卫 → 再物化/启动 agent」。

## 实现路径

### 1. `repogit`：归属判定与阻断（新增）

| 函数 | 职责 |
|------|------|
| `_normalize_repo_identity(value)` | `owner/repo` / `github:owner/repo` → `provider:owner/repo` 归一 |
| `workspace_path_identity(path)` | 按工作区布局 `{WORKSPACE_DIR}/{provider}/{owner}/{repo}[/...]` 反推归属仓 |
| `git_origin_identity(path)` | 读 `.git` 的 `remote.origin.url` 反推归属仓（补充取证） |
| `repo_binding_status(repo_key, workdir)` | 返回 `{ok, expected, actual, workdir, reason, source}` |
| `repo_binding_message(status)` | 可诊断阻断文案（期望仓/实际仓/cwd + 403 repo scope mismatch 根因说明） |
| `repo_session_mismatch_block(workdir, repo_key, agent_type, issue_num)` | 仅 git agent 生效；不一致返回 `{_error, _started:False}`，一致/非 git → `None` |
| `resolve_task_cwd(repo_key, agent_type, issue_id, raw_cwd, remap)` | cwd 派生：`task` → `issue_worktree` → `repo_root` → `process`（排序即优先级） |

判定规则（保守、可解释）：

1. `workdir` realpath 在 `workspace_repo_dir(repo_key)` realpath 之下 → `ok=True, source=path`；
2. 否则按工作区布局取证（`source=path`），再退回 origin URL（`source=origin`）；
3. 取证到的归属与目标仓 `provider:owner/repo` 一致 → 放行（覆盖符号链接/重定位 worktree）；
4. 取证失败（无证据）→ **不阻断**，只标 `reason=cwd_outside_target_repo, actual=""`，
   由调用方决定（避免误伤 cwd 为临时目录的既有场景）。

### 2. `inject_git_write_context`：env/prompt 注入

- 在 writable 自检**之前**先做归属判定：
  - `ok` → 清理 `GRAPE_GIT_REPO_MISMATCH*`，原逻辑不变；
  - 非 ok → `GRAPE_GIT_WRITABLE=false`、`GRAPE_GIT_DIR=""`、
    `GRAPE_GIT_REPO_MISMATCH=true` / `_REASON` / `_EXPECTED` / `_ACTUAL`，
    **不置** `GRAPE_GIT_READONLY*`、不置 `GRAPE_GIT_WORKSPACE_MISSING`；
    prompt 追加阻断块（不要在 foreign repo 上跑 git，403 repo scope mismatch 根因是 CWD 错挂）。
- 返回的 status `mode="repo_mismatch"`，供上游区分「只读 gitdir」「工作区缺失」「CWD 错挂」。

### 3. `agent.py`（worker）

- `cwd` 解析改用 `repogit.resolve_task_cwd(...)`（remap 仍是 `_remap_cwd`），
  记录 `source` 日志；git agent 任务行 cwd 缺失 → 落目标仓 `issues/<N>/<agent>`。
- 建树门禁去掉 `task.get("issue_session_id")` 依赖（`is_git_agent` + Issue 号即可）。
- 建树成功后把会话 cwd 收敛到返回的 worktree（同时同步 `task["cwd"]`、资源栈/用量采集的
  `cwd` 字段），保证后续物化与 `GRAPE_GIT_DIR` 同源。
- 建树/immediatly after 增加 `repo_session_mismatch_block` 守卫：不一致 → `_res.dispose()`
  并返回 `{_error, _started:False}`（fail-closed，延续 #3482 C 语义）。

### 4. `direct_executor.py`（direct）

- 同样去掉 `issue_session_id` 依赖（`_wt_wanted` 只看 `is_git_agent` + Issue 号）。
- 在物化**之前**加归属守卫（不符合 → `fail_task` + `_fail_event(code="repo_session_mismatch")`）。

## 关键决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 无取证证据时是否阻断 | 阻断 / 放行 | 放行 | 无证据阻断会误伤 cwd=临时目录等既有路径；Issue 要求「不一致时阻断」，一致性须有证据 |
| 归属取证顺序 | origin URL 优先 / 工作区布局优先 | 布局优先 | 布局是本仓唯一事实源（`workspace_repo_dir`），origin URL 仅补充 |
| 阻断语义 | 只读降级 / fail-closed | fail-closed | 延续 #3482（C）与 #2245：错挂 cwd 不能以 completed 收尾 |
| cwd 收敛时机 | 建树前 / 建树后 | 建树后 | worktree 路径由 `ensure_issue_worktree` 决定（含重建/隔离路径），以返回值为准 |

## 影响面

- `src/domains/runtime/engine/repogit.py`（新增 API，`inject_git_write_context` 扩展）
- `src/domains/runtime/engine/agent.py`（`_execute_task_impl`）
- `src/domains/runtime/engine/direct_executor.py`（`_execute_agent_inner`）
- `tests/runtime/test_issue_3752_session_repo_binding.py`（新增）
- `.github/workflows/lint.yml`（回归套件入 CI）

## 验证

```
python3 -m pytest -q tests/runtime/test_issue_3752_session_repo_binding.py \
                  tests/runtime/test_issue_2245_git_writable.py \
                  tests/runtime/test_repogit.py \
                  tests/runtime/test_issue_3482_workspace_order.py \
                  tests/runtime/test_issue_2514_workspace_binding.py
make lint && python3 scripts/check-arch.py
```