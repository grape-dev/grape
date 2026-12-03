# Plan: Issue #4933

## 设计

新增单一真源模块 `src/domains/runtime/engine/cascade_resume.py`：

- `mark_resume_from_cascade(task_id)`：给系统补偿取消的任务写幂等审计标记。
- `task_has_resume_marker(task_or_errors)`：识别标记。
- `revive_and_reissue(task_id)`：原子把带标记的 cancelled 任务纠正为 `queued`，
  回退事件为 pending，并 `sync_task_session_token(force=True)` 强制轮换 tk_。
- `upstream_delivered` / `issue_cancelled_recoverable`：判定「Issue 已取消但上游
  真实交付已落盘」，供 a2a / 自报放行。

## 接线

| 位置 | 改动 |
|------|------|
| `engine/service.py` `update_task_status` | 仅当关联事件 `cascade_reason` 为 report_missing_*（且非用户终止来源）时写标记；带标记的取消不即时撤销 tk_。 |
| `routes/events.py` `_redispatch_event` | 仅当被重派的旧任务带 `resume-from-cascade` 标记时，新任务补写同一溯源标记。 |
| `routes/tasks.py` `self_complete_task` | cancelled 且带标记时先 `revive_and_reissue` 再正常收尾。 |
| `routes/webhook.py` a2a 取消判定 | Issue 已 cancelled 但上游交付已落盘时放行下游（`recoverable=true`）。 |
| `engine/scheduler.py` 无会话自动重派 | 重派后强制换发 tk_。 |
| `vcs/release_guard.py` + `api/git_repo_api.py` | 新增 `chain_authorized`，同 `issue_session_id` 链内跨单写入隐式放行并落审计。 |

## 风险与缓解

- 误复活用户主动取消：只有带 `resume-from-cascade` 标记（源自 report_missing 级联）的任务才可复活；用户取消不写标记。
- 跨单放行被滥用：链授权只认同一 `issue_session_id` + 同仓库，且查询失败 fail-closed。
- token 换发失败：`token_reissued=false` 显式回传，不假装成功。