# Issue #4410 需求文档：工作区分支与基线分叉后的自愈对齐与人工升级

> 来源：Issue #4410（Spec 评论 id=203819195）+ VOD 需求审视（评论 id=203817724）
> 目标基线：`arch-weekly-11-ljt`

## 1. 背景与问题

生产实测（Loki，16:00–17:00 CST）：

- `workspace baseline mismatch ... reason=diverged` 1h 6 条 / 24h 220 条，约占全部 Task failed 的 44%；
- `reuse_branch_aligned` 24h **0 次**，`diverged_branch_kept` 仅 3 次；
- 同一 Issue 逐轮重派（1h 5 次 / 3 个 Issue），从不收敛。

代码事实（`src/domains/runtime/engine/repogit.py`）：

1. 复用分支处（`ensure_issue_worktree`）的分叉对齐只对 inspector（qa）或 `pushed=true` 生效；
   作者类 coding 且提交未推送时只记 `workspace.diverged_branch_kept ... (baseline gate will block by design)`。
2. 闸门 `_validate_issue_baseline`：`ahead>0 && behind>0` 直接 `_baseline_fail_or_warn(..., "diverged")`；
   `GRAPE_WORKSPACE_STRICT` 默认开 → 抛 `WorkspaceBaselineError`，agent 从未启动。
3. 于是「保护未推送工作」× 「闸门硬失败」= 确定性死循环：分支冻结、基线前进 → behind 单调增长，重试不可能成功。
4. 调度/重试层无「同 Issue 连续同因失败 → 停派 / 人工升级」逻辑（`needs-human` 无写入命中）；
   #4233 同一 task 同秒双发 failed，说明重试路径亦无去抖。
5. 失败日志在 #4023 已修截断，仍缺 expected_baseline 的 tip sha 与生成时间。

## 2. 目标

- **自愈**：作者类 coding 分支既 ahead 又 behind 且提交未推送时，先存旧 tip 到
  `refs/grape-preserved/issue-<N>-<sha12>`，再 rebase 对齐最新基线；**冲突或对齐失败才保留旧树并升级人工**。
- **升级与停派**：同一 Issue 连续 ≥2 次同因（diverged）失败 → `needs-human` 可见 + im 告警 +
  暂停该 Issue 自动重派；同一 task 同因在去抖窗口内只计一次。
- **派发前预检**：复用 worktree 前比较 `origin/<baseline>` tip，`behind` 超阈值（默认 50）先对齐。
- **可诊断**：失败日志补 expected_baseline tip sha 与生成时间，日志区分 `precheck_aligned` / `gate_blocked`。

## 3. 范围

### In Scope

- `src/domains/runtime/engine/repogit.py`：分叉保存、rebase 对齐、派发前预检、闸门诊断日志、
  计数 `reuse_branch_aligned` / `diverged_preserved` / `baseline_escalated`。
- `src/domains/runtime/engine/service.py`：按 issue 累计连续同因失败、同 task 去抖、升级动作
  （needs-human + im 告警 + 暂停重派）。
- `src/domains/runtime/vcs/api_client.py`：`add_issue_labels`（`needs-human` 可见 + 终态守卫停派复用）。
- `src/domains/runtime/im/notify.py`：复用 `notify_issue_event` 发 im 告警（不改公开契约）。
- 回归测试：`tests/runtime/test_repogit.py`、`tests/runtime/test_worktree_reuse_ahead_guard.py`、
  `tests/runtime/test_issue_2514_workspace_binding.py`、新增
  `tests/runtime/test_issue_4410_baseline_escalation.py`。

### Out of Scope

- 不改基线校验 fail-closed 的总原则（真冲突仍然阻断，只是先尝试自愈）。
- 不处理 #2136（陈旧快照）、#4401（worktree reset 回放旧基线）。
- 不改 PR 合并 / 回退流程。

## 4. 验收标准

- [ ] 构造「本地 feat 分支 ahead>0 且 behind>0 且未推送」：任务**不直接 failed**；
      旧 tip 落 `refs/grape-preserved/issue-N-<sha12>`；分支不再 behind（HEAD 对齐基线内容）；
      agent 正常启动。
- [ ] 对齐成功 / 冲突保留旧树并升级两种分支均有单测，`reuse_branch_aligned` 不再恒 0。
- [ ] 同一 Issue 连续 2 次同因失败 → `needs-human` 可见 + im 告警 + 自动重派暂停；同 task 重复失败去抖。
- [ ] 派发前预检生效：`behind > 阈值` 先对齐再派，日志区分 `precheck_aligned` 与 `gate_blocked`。
- [ ] 失败日志含 expected_baseline tip sha 与生成时间。
- [ ] 现有测试全部通过。