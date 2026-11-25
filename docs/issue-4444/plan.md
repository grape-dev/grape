# Plan — Issue #4444

## 1. `service.py`：周期增量重加密

- 抽 `_reencrypt_env_extra_batch(*, limit, last_id)`：
  - 选行口径与迁移/验收 SQL 一致：`env_extra IS NOT NULL AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'`；
  - keyset 分页（`id > last_id ORDER BY id LIMIT ?`）保证单轮失败行不重复选中；
  - 成功 `record_env_extra_plaintext("healed")`，失败保留原值 + `heal_failed`；
  - 写通道统一 `runtime_agent_tasks_write()`（单库持 `session_manager.db_lock`，三库持
    `owner_lock("runtime")`）。
- `_fn_migrate_env_extra_encryption()` 改为循环调用 batch（行为等价，测试锁定）。
- 新增 `_count_env_extra_plaintext_rows()` 与 `sweep_env_extra_plaintext_rows(*, batch_size=1000, max_batches=10)`：
  - 有界多批修复 → 统计剩余明文行 → `set_env_extra_plaintext_rows(remaining)`；
  - 返回 `{"batches","healed","failed","remaining"}` 供日志/测试。
- 常量 `ENV_EXTRA_REENCRYPT_BATCH_SIZE=1000`、`ENV_EXTRA_REENCRYPT_MAX_BATCHES=10`、
  `ENV_EXTRA_REENCRYPT_INTERVAL_SEC=3600`。

## 2. `insight/observability`：当前存量 Gauge

```python
ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC = "grape_env_extra_plaintext_rows_remaining"
ENV_EXTRA_PLAINTEXT_ROWS_GAUGE = Gauge(..., "Current plaintext agent_tasks.env_extra rows", registry=registry)
def set_env_extra_plaintext_rows(count): ...
```

## 3. `scheduler.py`：周期调度

- 模块级 `_last_env_extra_reenencrypt_at` + `_env_extra_reenencrypt_due(now=None)`。
- `scheduler_loop` 每 tick 检查是否到期；到期后 `run_with_distributed_lock("env_extra_reencrypt", ttl=600)`
  抢锁，`asyncio.to_thread(sweep_env_extra_plaintext_rows)` 执行，异常只 WARNING（不拖垮调度）。

## 4. `deploy/alerts.yml`

- `GrapeEnvExtraPlaintextRows`：`max(grape_env_extra_plaintext_rows_remaining) > 0`，`for: 30m`，warning。
  描述指向 `202611220003` 与周期 sweep。

## 5. 读侧告警按行去重 + agent 归属

- `_plaintext_alert_allowed(host, kind, row_id="", now=None)`：key 加行 id（缺省 `*`）。
- `decrypt_env_extra(..., agent_type="")` → `_handle_plaintext_row` → `_plaintext_report`：
  文案附 `agent=`，仍只输出 host/kind/row/outcome/keys/agent，绝不输出值。
- `service.get_task` / `sync_task_session_token` 传入 `agent_type`。

## 6. 测试（`tests/runtime/test_issue_4444_env_extra_cycle.py`）

| 切片 | 用例 |
|------|------|
| 写入回归 | 轮换后列 `enc:v1:`；加密失败不写明文 + `write_refused` |
| 周期修复 | sweep 修明文 + Gauge=0；失败行保留 + Gauge>0 且可重试 |
| 有界批 | `max_batches` 限制处理量 |
| 指标 | Gauge 注册、setter 生效 |
| 告警 | 同任务一次、不同任务各自一次、文案含 agent 不含值 |
| 调度 | `_env_extra_reenencrypt_due` 假时钟间隔判定 |

## 提交拆分

1. `docs: #4444 spec/plan/task`
2. `test: #4444 cover periodic reencrypt, plaintext gauge and per-row alert`
3. `feat: #4444 periodic env_extra reencrypt + plaintext rows gauge`
4. `chore: #4444 wire scheduler sweep and alert rule`