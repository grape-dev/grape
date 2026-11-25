# Plan — Issue #4444

## 1. `service.py`：周期增量重加密

- 抽 `_reencrypt_env_extra_batch(*, limit, last_id)`：
  - 选行口径与迁移/验收 SQL 一致：`env_extra IS NOT NULL AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'`；
  - keyset 分页（`id > last_id ORDER BY id LIMIT ?`）保证单轮失败行不重复选中；
  - 成功 `record_env_extra_plaintext("healed")`，失败保留原值 + `heal_failed`；
  - 回写带**原值 CAS**（`AND env_extra=?...` 读到时的原文）+ rowcount 判定，rowcount=0 记
    `heal_skipped` 不覆盖（QA 复审 Required-1：sweep 只持 `owner_lock("runtime")`，与
    `sync_task_session_token` 的 `db_lock` + MySQL 命名锁不互斥，无 CAS 会用旧明文快照
    覆盖刚轮换的新信封 → token 回退）；
  - 写通道统一 `runtime_agent_tasks_write()`（单库持 `session_manager.db_lock`，三库持
    `owner_lock("runtime")`）。
- `_fn_migrate_env_extra_encryption()` 改为循环调用 batch（行为等价，测试锁定）。
- 新增 `_count_env_extra_plaintext_rows()` 与 `sweep_env_extra_plaintext_rows(*, batch_size=1000, max_batches=10)`：
  - 有界多批修复 → 统计剩余明文行 → `set_env_extra_plaintext_rows(remaining)`；
  - 失败行 id 汇总（≤20）进 `[4444-sweep]` 日志，并单独打一条「需人工介入」WARNING
    （QA 复审 Required-2：告警描述指引值班查该日志，必须能定位行）；
  - 返回 `{"batches","healed","skipped","failed","failed_ids","remaining"}` 供日志/测试。
- 常量 `ENV_EXTRA_REENCRYPT_BATCH_SIZE=1000`、`ENV_EXTRA_REENCRYPT_MAX_BATCHES=10`；
  周期间隔**单点定义**在 `scheduler._ENV_EXTRA_REENCRYPT_INTERVAL_SEC=3600`（service 不再
  重复声明，避免两处常量漂移）。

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
- 节流表有界（QA 复审 Minor）：插入前淘汰窗口外 key，再按 LRU 裁到
  `PLAINTEXT_ALERT_MAX_KEYS=4096`；另有每 `(host, 行类型)` 每窗口
  `PLAINTEXT_ALERT_MAX_PER_HOST_KIND=20` 条的聚合上限，避免行级粒度把告警刷成 N 条/小时。

## 6. 测试（`tests/runtime/test_issue_4444_env_extra_cycle.py`）

| 切片 | 用例 |
|------|------|
| 写入回归 | 轮换后列 `enc:v1:`；加密失败不写明文 + `write_refused`；批处理回写带 CAS |
| 周期修复 | sweep 修明文 + Gauge 反映全局存量；失败行保留 + 可重试 + `failed_ids` 上报 |
| 并发安全 | 轮换中 sweep 回写 CAS 未命中 → `heal_skipped`，不覆盖新信封 |
| 有界批 | `max_batches` 限制处理量 |
| 指标 | Gauge 注册、setter 生效 |
| 告警 | 同任务一次、不同任务各自一次、文案含 agent 不含值；节流表上界 + 聚合上限 + 窗口淘汰 |
| 调度 | `_env_extra_reenencrypt_due` 假时钟间隔判定；间隔常量单点在 scheduler |
| 日志可定位 | 失败行 id 进 `[4444-sweep]` 日志并给出处置指引 |
| 断言口径 | sweep/Gauge 为全局计数，全部用调用前后快照 delta 对账（不写死绝对数） |

## 7. CI 接线（QA 复审 Required-3）

- `.github/workflows/lint.yml`：新增 `Env_extra periodic re-encrypt sweep regression (issue #4444)`
  step，执行本单套件 + `test_issue_3770_env_extra_plaintext.py`（CAS 不变量同源）。
- `.github/workflows/windows-smoke.yml`：同族补一条本单套件 step；并修正 #3770 step 的
  用例路径（tests 已按域迁到 `tests/runtime/`，旧路径会让该 step 直接 file-not-found）。

## 提交拆分

1. `docs: #4444 spec/plan/task`
2. `test: #4444 cover periodic reencrypt, plaintext gauge and per-row alert`
3. `feat: #4444 periodic env_extra reencrypt + plaintext rows gauge`
4. `chore: #4444 wire scheduler sweep and alert rule`
5. `fix: #4444 sweep CAS + failed row ids + bounded alert throttle`（QA 复审 R1/R2 + Minor）
6. `ci: #4444 wire env_extra cycle suite into lint and windows-smoke`（QA 复审 R3）
7. `docs: #4444 record review revisions`