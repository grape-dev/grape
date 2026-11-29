# Plan: Issue #4429

## 设计

### 1. 基址闸门自愈（`repogit.py`）

`_validate_issue_baseline` 判 `ahead>0 && behind>0` 时，若当前分支属 `feat/issue-*`
且工作区干净，调用 `_self_heal_diverged_branch`：

1. `_preserve_diverged_branch` 把旧 tip 存 `refs/grape-preserved/issue-N-<sha12>`；
2. 先 `git rebase origin/<baseline>`（保留提交历史）；
3. rebase 冲突 → `--abort`，`format-patch` 记录自有提交 → `reset --hard origin/<baseline>`
   → `git am --3way` 重放；
4. 重放仍失败 → `am --abort` + `reset --hard <preserved ref>` 恢复原 tip，按原
   STRICT 语义显式失败（提交不丢）。

只对 `feat/issue-*` 生效，非本流水线分支/脏树保持原阻断，避免误重置人工分支。

### 2. 请求级 STRICT

- `normalize_workspace_strict`：仅接受显式开关字面量，归一 `"0"/"1"`；非法 → `None`。
- A2A：`A2AHandoffBody.workspace_strict`（body 顶层优先）+ `payload.workspace_strict`，
  归一后写入事件 payload 与 `evt["_env_extra"]["GRAPE_WORKSPACE_STRICT"]`；
  跨流水线交办同样透传。
- 任务 env：`build_task_env` 新增 `workspace_strict` 参数；`event_pipeline`
  入队与 `direct_executor` 从 evt payload 兜底注入。
- 消费端 `repogit._workspace_strict(override)` 优先级不变：任务 env > 进程 env > 默认 1。

### 3. 恢复端点

`POST /api/issues/{issue_id}/workspace/reset`（`require_no_session_token`）：

- 按 `issue.id` 查 `repo_key/issue_number`；
- 默认 `agent=coding`，可选 `pr_number`；
- `cleanup_issue_worktree` 先由归档守卫保留未推送提交/补丁再移除；
- 工作区不存在直接成功（幂等）；拒绝删除如实返回；
- 写 `admin_action` 审计事件（actor/issue/workdir/result）。

### 4. 失败可操作

`WorkspaceBaselineError` 文本与 `to_dict()` 增加 `recovery_endpoint`、
`recovery_example`；`format_one_line`/`parse_baseline_error_text` 与 `to_dict` 同构。

## 测试

`tests/runtime/test_issue_4429_workspace_self_heal.py`：

- rebase 自愈保留自有提交；
- rebase 失败 → reset+重放；
- 重放冲突 → 显式失败 + preservation ref；
- 请求级 strict=0 降级；
- strict 归一/payload 提取；
- reset 端点幂等 + 审计 + 非法 agent 拒绝。

回归：`test_issue_2514_workspace_binding.py`、`test_worktree_reuse_ahead_guard.py`、
`test_issue_4023_baseline_failure_visibility.py` 按新语义更新。