# Issue #4410 方案设计：分叉自愈对齐 + 连续同因失败升级

> 阶段：coding（实现方案）｜基线：`arch-weekly-11-ljt`

## 1. 方案总览

复用既有基础设施（`refs/grape-preserved/`、`_preserve_diverged_branch`、
`_reset_branch_to_baseline`、`_branch_vs_baseline`、`WorkspaceBaselineError`）把
「分叉直接 block」改为「**先尝试对齐、失败再升级**」：

```
派发前预检(repogit.precheck_baseline_alignment)
      │  behind > 阈值(默认50)  →  preserve + 对齐   →  日志 workspace.precheck_aligned
      ▼
ensure_issue_worktree
      │  复用/建树后（闸门前）→ 分叉且作者类未推送 →  preserve + rebase  →  workspace.reuse_branch_aligned
      ▼
_validate_issue_baseline（最后防线）
      │  仍分叉 → 再尝试一次对齐
      │    ├ 成功 → workspace.diverged_aligned（继续启动 agent）
      │    └ 冲突/脏树 → rebase --abort 保留旧树 → workspace.gate_blocked →
      │                 WorkspaceBaselineError(reason=diverged_unaligned, expected_baseline_tip, ..._tip_at)
      ▼
service.fail_task（同 Issue 连续同因计数）
      │  第 2 次同因 → needs-human 标签 + im 告警 + issue 置 awaiting_input（暂停自动重派）
      │  同 task 同因在同一去抖窗口内只计一次
      ▼
a2a_terminal_guard（既有）：Issue 含 needs-human → coding 派发短路 needs_human_terminal
```

## 2. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 未推送提交处理 | 丢弃 / 硬失败 / 保存后 rebase | **保存后 rebase** | 不丢工作且能自愈（Spec 决策表） |
| 对齐失败处理 | 继续重试 / 保留旧树+升级 | **保留旧树+升级** | 避免必败热循环 |
| 连续失败计数键 | task / issue | **issue** | 同一 Issue 反复重派才是根因 |
| 计数落点 | 新增子系统 / 复用 #4023 计数 | **复用 service._baseline_failure_state** | #4023 已按 issue+reason 计数；本次扩 task 去抖 + 升级动作 |
| 升级阈值 | 与 #4023 打点阈值同值 | **独立阈值，默认 2**（`GRAPE_BASELINE_ESCALATE_THRESHOLD`） | 验收要求「连续 2 次即升级」；#4023 的 3 次 ERROR 打点契约为既有测试锁定，不破坏 |
| 暂停重派载体 | 新开关 / 既有状态机 | **既有 `mark_issue_manual_status`（awaiting_input）+ needs-human 标签** | 巡检/派发两侧既有判据都能识别，零新机制 |
| behind 阈值 | 固定 / 配置化 | 配置化默认 50（`GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD`） | 适配基线大前进 |

## 3. 实现明细

### 3.1 repogit.py

1. `WorkspaceBaselineError` 增加 `expected_baseline_tip`（基线 tip sha12）与
   `expected_baseline_tip_at`（tip 提交时间 ISO）：写入 `to_dict()` / `format_one_line()` /
   `_BASELINE_ERROR_FIELDS` / `parse_baseline_error_text`，保持「对象来源」与「worker 字符串来源」同构
   （#4023 契约不回归：`format_one_line() == str(err)`、round-trip 相等）。
2. 计数器：模块级 `_WORKSPACE_METRICS`（`reuse_branch_aligned` / `diverged_preserved` /
   `baseline_escalated` / `diverged_align_failed` / `precheck_aligned`），只读视图
   `workspace_metrics()` 供观测与单测断言。
3. `_preserve_tip_ref(work_dir, issue_num, token)`：把 worktree/分支的 HEAD tip 落
   `refs/grape-preserved/issue-N-<sha12>`（幂等，同 sha 同 ref）。
4. `align_diverged_worktree(work_dir, issue_num, agent_type, base_branch, token, repo_key, source)`：
   - 有脏改动 → 不对齐（`reason=dirty`，保留旧树）；
   - preserve 旧 tip（失败 → `reason=preserve_failed`，不对齐，避免「删工作」）；
   - `git rebase origin/<base>`；失败 → `git rebase --abort` 回退旧树（`reason=rebase_conflict`）；
   - 成功 → 校验 `HEAD...origin/<base>` 的 behind == 0（否则 `reason=head_not_aligned`）。
5. `precheck_baseline_alignment(...)`：`_branch_vs_baseline` 判 behind；超阈值时
   - ahead==0 → 直接重置到基线（无工作可丢），日志 `workspace.precheck_aligned mode=ff`；
   - ahead>0 且已有 worktree → `align_diverged_worktree(source="precheck")`，日志
     `workspace.precheck_aligned mode=rebase`；
   - 无 worktree → 记 `workspace.precheck_skipped reason=no_worktree`，交给建树路径处理。
6. `ensure_issue_worktree`：
   - 复用路径（已存在合法 worktree，作者类、未推送、分叉）→ 就地 preserve+rebase；
     成功记 `workspace.reuse_branch_aligned`（`reuse_branch_aligned` 计数 +1），失败保留旧树复用；
   - 建树路径（分支 ref 仍在）→ `worktree add --force` 后、`save_baseline`（保真基线）之前对齐，
     保证保真基线取的是对齐后的树；
   - 闸门 `_validate_issue_baseline`：分叉 → 再尝试一次对齐；成功 `workspace.diverged_aligned`
     并继续；失败 `workspace.gate_blocked`（含 expected tip sha/生成时间）→ 抛错升级。
7. inspector（qa）与「已推送」分支保持既有语义（拒绝复用 → 按基线重建干净树），不 rebase。

### 3.2 service.py（升级与停派）

- `_record_baseline_failure(issue, reason, task_id="")`：新增 task 去抖 —— 同一 issue 上
  「同一 task + 同一 reason」在窗口内重复上报只计一次（`deduped=True`，不推进计数）。
- `_escalate_baseline_issue(task, struct, record)`：达阈值（`GRAPE_BASELINE_ESCALATE_THRESHOLD`，默认 2）
  且该 issue 未升级过时执行一次：
  1. `mark_issue_manual_status(repo_key, issue, "needs_human_baseline")` → 暂停自动重派；
  2. `VcsApiClient.add_issue_labels(issue, ["needs-human"])` → 标签可见 + 终态守卫停派；
  3. `im.notify.notify_issue_event(repo_key, issue, "needs_human", text)` → im 告警；
  4. ERROR 日志 `baseline_mismatch_escalated` + `baseline_escalated` 计数。
  全链路 best-effort（每一步独立 try/except），失败不影响 fail_task 主流程。
- `GRAPE_BASELINE_ESCALATE=0` 可整体关闭（默认开）。
- 升级标记随 `_reset_baseline_failure`（任务成功）一并清除，人工解除后不残留。

### 3.3 vcs/api_client.py

`add_issue_labels(issue_number, labels)`：读当前标签 → 合并去重 → PATCH `/issues/{n}`；
labels 形态按平台卡（`labels_array_form` → 数组，否则逗号串）；GitLab 用 `add_labels`；
GitCode/Gitee 的 PATCH 必填 `repo`（`issue_body_repo_bare`）与 `title`（回取）。
幂等：已含目标标签直接返回 `changed=False`，不重复写。

## 4. 风险与缓解

| Risk | Impact | Mitigation |
|------|--------|-----------|
| rebase 改写未推送历史 | High | 先落 preserved ref；冲突 `rebase --abort` 回退旧树；单测覆盖 |
| 对齐后 agent 基于错误基线继续 | Low | 对齐后校验 behind==0，不满足即按失败处理 |
| 暂停重派误伤正常任务 | Med | 仅连续同因触发；阈值可配；任务成功即清链；`grape tasks`/人工可解除 |
| im 告警风暴 | Med | 每 issue 只升级一次（escalated 标记）+ 同 task 去抖 |
| 破坏 #4023 既有日志/落库契约 | Med | 新字段插在 requested_baseline 之后、`parse` 回填默认空串，`test_issue_4023` 全绿 |

## 5. 测试计划

- `tests/runtime/test_repogit.py`：闸门分叉自愈（本地 commit 未推 + 基线前进 → 返回 worktree、
  旧 tip 落 preserved ref、behind==0、`reuse_branch_aligned`>0）。
- `tests/runtime/test_worktree_reuse_ahead_guard.py`：`coding unpushed diverged` 由「阻断」改为
  「保存后 rebase 对齐」；冲突场景仍阻断。
- `tests/runtime/test_issue_2514_workspace_binding.py`：闸门分叉用例改为「自愈对齐」，
  冲突场景保留 `WorkspaceBaselineError`（fail-closed 原则不回归）。
- 新增 `tests/runtime/test_issue_4410_baseline_escalation.py`：
  连续 2 次同因升级（标签/暂停/im）、同 task 去抖、成功清链、预检对齐日志与阈值、
  expected_baseline tip sha/生成时间。