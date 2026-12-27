# Issue #7692 — 方案设计

## 模块与数据

新增 `src/domains/runtime/issue_backfill.py`，runtime 域归属：

- `grape_t_issue_backfill_batch`：批次行。`active=1` 表运行中，完成后置 `NULL`；
  `UNIQUE(repo_key, active)` 保证同仓库只有一个运行中批次（NULL 可多行）。
- `grape_t_issue_backfill_item`：明细行。每条 Issue 的成功 / 失败 / 跳过 + 原因 +
  事件 seq。

批次表与明细表惰性 `CREATE TABLE IF NOT EXISTS`，存量库首次调用即建，不依赖
`_create_tables` 老轨。批次行记录 `heartbeat_at`：超过
`ISSUE_BACKFILL_STALE_SECONDS` 无心跳的运行中批次在下次触发时收口为失败并释放
`active` 锁，进程崩溃重启后可自愈重跑。

## 枚举

`VcsApiClient.list_open_issues()` 新增只读方法，按平台方言分页拉 open Issue
（`state=open` / `state=opened`），沿用现有 `_generic_path`/`_request`。返回
`number/title/user_login`；GitHub 的 issues 响应会夹带 PR，带
`pull_request`/`merge_request` 的条目一律排除。token 用
`repo_token_for(repo_key)` 现取，避免持有一次性请求令牌。

## 跳过判定（只读既有台账）

对每个 open Issue：

1. 非正数 / 合成卡号 → 跳过，`reason=invalid_issue_number`。
2. `find_event_by_idempotency_key(repo_key, backfill:{n}:issue_opened)` 命中 →
   跳过，`reason=already_dispatched`，记录既有 seq。
3. `issue.status` 属于 `completed` / `cancelled`，或 `completed_reason` 非空 →
   `reason=issue_done`。
4. `issue_state` 存在该 Issue 行（已入链）→ `reason=already_dispatched`。
5. `events` 存在该 Issue 的 Issue/PR 族事件 → `reason=already_dispatched`。

## 补发

复用 `issues_center._issue_opened_pipeline_trigger`（`issue_opened` 原生 payload
构造 + `run_pipeline` 路由），新增可选 `backfill_batch_id`：payload 增
`backfill=true`、`backfill_batch_id`、`_grape_internal_trigger=true`（内部触发，
跳过台账回流判定，与建单直发同语义）。

补发成功后用 `event_store.set_event_idempotency_key(seq, key)` 把单条幂等键写入
事件行，受既有 `(repo_key, idempotency_key)` 唯一索引保护；重跑同键由第 2 步
预检查短路返回既有 seq，不重复派发。

## 批次锁与异步

`start_backfill(repo_key, trigger)`：

- 先把心跳超时的运行中批次收口为失败（`active=NULL`），释放僵尸锁。
- 事务内先查运行中批次（`active=1`）→ 命中即返回（`reused=true`）。
- 非手动触发在复用窗口内直接复用刚完成的批次；手动触发始终新建以满足重跑。
- 否则插入 `active=1` 批次；`UNIQUE(repo_key, active)` 撞唯一索引 → 回读运行
  中批次返回（跨进程互斥）。
- 新批次起后台 daemon 线程执行，接口立即返回批次。

托管完成钩子 `_finalize_host_write` 在 `payload.hosted is not False` 时调用
`start_backfill(..., trigger="hosting")`；凭据缺失（`hosted=false`）不入队。

## 管理端入口

`src/domains/mgmt/routes/repos.py` 新增：

- `POST /api/repos/{owner}/{repo}/issue-backfill`：`check_repo_access` 且平台
  管理员/Worker 或本仓托管人方可手动重跑，返回批次（运行中复用）。
- `GET /api/repos/{owner}/{repo}/issue-backfill`：同口径鉴权，返回最近批次及
  明细（可按 `batch_id` 查）。

## 测试

`tests/runtime/test_issue_backfill.py`：真实枚举（含 GitHub PR 排除）、跳过判定
（issue_done / already_dispatched / invalid_issue_number）、补发成功且 payload 带
回填标记并写回单条幂等键、幂等重跑复用既有 seq、批次并发互斥（第二次 trigger
复用运行中批次）、僵尸批次自愈、已完成批次复用、统计计数与幂等键写回契约；
补发链路走真实 `_issue_opened_pipeline_trigger` 构造 payload，仅在流水线落库处打桩。