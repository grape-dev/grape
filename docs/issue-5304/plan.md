# Issue #5304 Plan

## 1. QA 派发失败显式化

- 新模块 `src/domains/runtime/engine/qa_dispatch_recovery.py`：
  `handle_qa_dispatch_failure` 落 failed（复用 #4238
  `mark_issue_failed_if_no_active_nodes`）、发 Issue 告警、按环境变量退避重试
  （`GRAPE_QA_DISPATCH_RETRY_ATTEMPTS` / `GRAPE_QA_DISPATCH_RETRY_DELAY`）。
- 接线点 `service._auto_advance_after_complete`（worker complete_task 与 direct
  `run_auto_advance_hook` 共用），仅在 `next_role=qa` 且首次失败时触发，避免递归重试。

## 2. PR merged 状态回写

- `issues_center.writeback_issue_on_pr_merged`：条件 UPDATE 仅命中
  `active/processing`，有在跑任务/已终态/已 pending_review 时 noop，不改 stage。
- `event_pipeline.run_pipeline` 在 PR merged 路由前调用，幂等且保留 SRE 部署链路。

## 3. resume 追补消息

- `event_pipeline` 对 cancelled/failed 单的用户评论落
  `events(status=skipped, _terminal_suppressed.reason=issue_terminal_pending)`。
- 新模块 `src/domains/runtime/engine/terminal_replay.py`：按事件 seq 收集未补投消息，
  按合并上下文 ≤1800 字符分批（单条超长整条成批、不截断），每批派发一条 a2a 事件且
  仅标记该批 seq；成功后标记 `replayed`，失败保留待下次 resume 重试。

## 数值登记（B2 五源）

> 规则 B2「代码不允许有魔鬼数字」：以下默认值按「五源之一 = 本项目已记录该数值
> （含 rationale）」登记，均非实测值，env 仍为权威可覆盖项。

- `qa_dispatch_recovery._DEFAULT_ATTEMPTS = 3`：QA 派发仅针对「coding 完成 → qa」
  单次自动推进；失败常见于引擎短暂离线或入队抖动，3 次指数退避（60s→120s→240s，
  单次封顶 300s，总窗口 ≈ 7min）足以覆盖一次引擎重启窗口，又不会在持续故障时
  长时间 failed↔resume 抖动；耗尽后保留 failed + 可见告警交人工。
- `qa_dispatch_recovery._DEFAULT_BASE_DELAY = 60`、`_MAX_DELAY = 300`：与本项目既有
  #496 `src/domains/runtime/pr_merged_sre_retry.py:31-35` 的退避常量（base=60 /
  max=300）保持同一口径，避免两套派发重试各自漂移。
- `issues_center._pr_merged_recheck_delay()` 默认 30、`_pr_merged_recheck_max_attempts()`
  默认 10：PR merged 回写为 eventually-consistent，30s 首次复查给平台 writeback 收敛
  时间；10 次 × 30s ≈ 5min 为复查上限，耗尽后发可见告警，避免在途单无限复查。

## 验证

- `tests/runtime/test_issue_5304_silent_failure_recovery.py`（24 用例）
- `tests/runtime/test_repogit.py`、`test_issue_3482_workspace_order.py`、
  `test_issue_2245_git_writable.py`
- `make lint`、`python3 scripts/check-arch.py`

## 复审修复（QA 锚点 edd1c3cef8）

- **AC1 主失败路径**：`_fail_event` 先置 failed 导致恢复入口条件 UPDATE（仅
  active/processing）返回 False 而早退；新增
  `issues_center.issue_is_failed_without_active_nodes`，把「已因本次失败置 failed
  且无在跑节点」视为可恢复，继续挂重试链+可见告警。
- **AC2 复查窗口 give up**：PR merged 延迟复查耗尽时新增可见 Issue 告警（不再只记
  warning 静默停留 processing）。
- **异常分支 next_role**：以已解析场景 next 回填，仅在 coding→qa 边触发恢复，
  避免非 qa 目标被误升级为「QA 派发失败」。
- **终态待补投守卫顺序**：#4170 交付终态守卫对 cancelled/failed 单放行，交由
  #5304 待补投守卫落库，保证「已合 PR + 仓库 closed」的终态单追补消息可补投。
- **待补投写入 0 边角**：`append_terminal_suppressed_event` 返回 0 时不再伪装已排队，
  显式告警并放行后续处理。
- **Minor**：告警复用公开 `post_issue_comment_ledgered`；`terminal_replay` 游标读回
  纳入锁内；writeback 状态集合从 `_PROGRESS_SOURCE_STATUSES` 单源派生并**收窄为
  active/processing**（不含 awaiting_input，维持 #1573「awaiting_input 不恢复、
  stage 仍推进」契约；stage=qa 下纳入 awaiting_input 会被 #1573 立即
  `_resume_issue_waiting` 拉回 processing，净状态非 pending_review，违背 AC2 口径）。
