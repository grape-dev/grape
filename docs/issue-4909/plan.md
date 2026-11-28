# Plan: Issue #4909 实现方案

## 改动面

| 文件 | 改动 |
|---|---|
| `src/api/a2a_dispatch_idempotency.py`（新增） | fingerprint 规范化、事件扫描预检、台账原子占位/绑定/释放、closed 判定、留痕 |
| `src/api/a2a_dispatch_guard.py` | `append_guarded_a2a_event` 增加可选 `fingerprint`：落库前台账占位、成功绑定 seq、失败/未落库释放 |
| `src/domains/runtime/routes/webhook.py` | A2A 入口：计算 `dispatch_fingerprint` 写入 payload；completed 幂等预检；closed 拒绝门禁；透传 fingerprint 给原子门禁 |
| `src/kernel/repo_key.py` | 新增 `A2A_GATE_DUPLICATE_FINGERPRINT` 错误码与映射 |
| `src/domains/runtime/engine/run_identity.py` | `ensure_task_run` 条件 UPDATE 原子分配 run_id；新增 `new_unique_task_id` |
| `src/domains/runtime/pipeline/event_pipeline.py`、`engine/service.py` | task_id 生成改用 `new_unique_task_id`（撞号重试） |
| `src/domains/runtime/routes/issues.py` | `completed_at` 与 `created_at` 同用 `normalize_event_time`；detail 增加 `attachments_count`（与列表批量映射同源） |
| `src/domains/runtime/migrations/a2a_dispatch_fingerprint.py`（新增）+ `src/api/db_setup.py` | 迁移 `202611280003` 注册台账表（safe + post_check，字面量登记） |
| `configs/table_ownership.json` | 登记新表归属 runtime |
| `tests/runtime/test_issue_4909_dispatch_idempotency.py`（新增） | 四类回归用例 |

## 语义边界

- fingerprint 只对「已完成」命中提前幂等返回；活跃态重复仍走 #1667 `duplicate_a2a`、
  #1770 `active_dispatch` / 排队三态，保持既有对外 reason 与 `original_event` 契约。
- 台账窗口 `A2A_FINGERPRINT_WINDOW_SECONDS`（默认 120s，1–3600 可配）。
- 台账行指向的事件不存在或为 failed/cancelled/timeout → 回收占位，允许重试。
- closed 门禁判据：`issue.status == closed` → 直接拒绝；否则 VCS `get_issue_state`；
  读失败 fail-open（不因 DB/VCS 抖动阻断在途派发）。
- 迁移表 DDL 幂等（`CREATE TABLE IF NOT EXISTS`），失败抛出由执行器重试不盖章。

## 测试计划

`tests/runtime/test_issue_4909_dispatch_idempotency.py`：
- S1：同 payload 活跃/完成窗口均只建一个任务；不同 payload 不合并；窗口过期可重派。
- S2：reader / endpoint 两路 closed 拦截，拒绝响应含 `issue_closed`、不建任务、`event_skipped` 留痕。
- S3：4 线程并发 claim 仅 1 路胜出；3 线程 `ensure_task_run` 同一 run_id；task_id 撞号重试。
- S4：`created_at`/`completed_at` 同口径 UTC；detail `attachments_count` 与批量映射一致；
  canonical payload 忽略易变字段、实质变更换 fingerprint。
- 回归：`test_repogit`、`test_issue_3482_workspace_order`、`test_issue_2245_git_writable`、
  `test_migration_track_guard`、A2A 门禁/排队既有用例（与基线失败集一致）。