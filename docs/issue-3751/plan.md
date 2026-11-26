# Issue #3751 方案设计（Plan）

## 1. 数据层

新表 `grape_t_obs_runtime_credential_rejects`（归 insight，与 `obs_webhook_rejects` 同族）：

```sql
CREATE TABLE IF NOT EXISTS grape_t_obs_runtime_credential_rejects (
    id                VARCHAR(32) NOT NULL PRIMARY KEY,  -- 写入方生成 32 位字符串 UUID（禁自增）
    token_fp          TEXT NOT NULL DEFAULT '',   -- sha256:<12>（绝不存明文/前缀）
    ip                TEXT NOT NULL DEFAULT '',
    method            TEXT NOT NULL DEFAULT '',
    path              TEXT NOT NULL DEFAULT '',   -- /api/runtime/claim 等，去掉 query
    reason            TEXT NOT NULL DEFAULT '',   -- bad_prefix / not_found / inactive
    credential_id     INTEGER NOT NULL DEFAULT 0, -- 0 = 行不存在（无法解析）
    credential_status TEXT NOT NULL DEFAULT '',   -- inactive 时的实际状态；none = 无该行
    created_at        TEXT NOT NULL DEFAULT ''    -- ISO(UTC)，字符串比较=时间比较
)
```

索引（单索引覆盖两类读：`created_at` 在前供时间窗/留存清理，`token_fp`/`ip` 作覆盖列供维度聚合；
MySQL 下三列均带 191 前缀，否则 TEXT 建索引报 1170）：

- `idx_grape_t_obs_runtime_credential_rejects_time_dim (created_at, token_fp, ip)`。

归属登记：`configs/table_ownership.json` → `"grape_t_obs_runtime_credential_rejects": "insight"`。

## 2. 写入链路（请求路径上零阻塞）

```
_auth_credential / _require_credential_ctx  (401)
        │  best-effort（任何异常都不改 401 语义）
        ├─ log.warning(...)  ← 同步、纯内存
        └─ insight.public.record_runtime_credential_reject(...)
                 │
                 ├─ Counter grape_runtime_credential_reject_by_reason_total{reason}.inc()   (旁路)
                 └─ BoundedRowWriter.enqueue(row) → 有界队列(1024) → daemon 线程攒批(≤100) → executemany
```

- `OBS_RUNTIME_CRED_REJECTS=1`（默认）队列模式；`sync` 同步落库（测试/无后台线程环境）；
  `0` 整体关闭（只留日志）。
- 队满丢弃并计数，**绝不阻塞调用方**（与 #3750 验收同口径）。
- 写线程实现从 #3750 抽成 `bounded_writer.BoundedRowWriter`，两个台账共用；
  `webhook_rejects._RejectRecorder` 保留原名与构造函数签名（既是子类也是兼容面）。

## 3. 告警求值（平台规则 → 每维一条事件）

指标体系分三类，本轮新增第三类：

| 类别 | 形态 | 现有规则 |
|------|------|---------|
| 仓库维度 `_repo_metrics()` | `{repo_key: {metric: value}}` | task_stuck / failure_rate / webhook_token_mismatch … |
| 平台单维 `_platform_metrics()` | `{metric: value}`（dim=global） | db_pool_usage / http_5xx_rate … |
| **平台多维 `_platform_dim_metrics()`** | `{metric: {dim_key: value}}` | **runtime_credential_rejected（本 Issue）** |

`evaluate_rules()` 的 platform 分支改为：若该 metric 在 `_platform_dim_metrics()` 里，
维度集合 = 本轮存在期内的全部 dim_key（每维一条事件）；否则退回单维 `global`。
事件行照旧写 `obs_alert_events(level='platform', dim_key='cred:<fp>@ip:<ip>', repo_key='')`，
用户面查询仍按 `level='user'` 过滤（§5.3 三层边界不变）。

维度存在期 30 分钟（`RUNTIME_CRED_REJECT_PRESENCE_SEC=1800`）> 统计窗口 10 分钟
（`RUNTIME_CRED_REJECT_WINDOW_SEC=600`）：停掉重试后 10 分钟内计数归 0，而维度仍在集合里
→ 走 resolved 分支；否则维度被摘掉、已 firing 的事件永远等不到恢复（#3750 踩过的坑）。
`_pending` 陈旧态清理沿用现有「本轮维度集合之外」逻辑，天然覆盖。

种子规则（幂等 seed，不覆盖用户改过的阈值）：

```
name=runtime_credential_rejected_repeat  metric=runtime_credential_rejected
level=platform  comparator=gt  threshold=5  window_sec=600  for_sec=0
severity=warning  seed_source=GrapeRuntimeCredentialRejectByReason
```

`for_sec=0`：连续拒绝本身就是「持续重试」信号，10 分钟窗口已起到抑制抖动作用；
事件级去重由 `(rule_id, dim_key, status='firing')` 保证，不会每轮刷行。

## 4. Prometheus / 运维面

- `grape_runtime_credential_reject_by_reason_total{reason}`：三值枚举标签，无基数风险；
- `deploy/alerts.yml` → `GrapeRuntimeCredentialRejectByReason`：
  `sum by (reason) (increase(grape_runtime_credential_reject_by_reason_total[10m])) > 5`，`for: 5m`，warning；
- 留存：14 天，`maybe_cleanup()` 每小时最多一次，挂在 `main.py` / `server_tasks.py` 的 obs sample 循环。

## 5. 日志口径

```
runtime credential rejected: fp=sha256:xxxxxxxxxxxx ip=124.243.148.211 method=POST
  path=/api/runtime/claim cred_id=- status=none reason=not_found
```

- 保留子串 `runtime credential rejected` 与字段顺序 `... ip=<ip> ...`，
  SRE 既有 grep（`runtime credential rejected.*ip=<ip>`）继续可用；
- `prefix=` 移除 → 改为 `fp=`：10 字符前缀也是凭据材料（#860），指纹可精确分组且不可逆。
- 429/封禁升级摘要（`prefixes=`）沿用同一口径：`_reject_auth_failure` 传给
  `record_failure` 的维度值也是 `token_fingerprint(token)`（`sha256:<12>`），
  摘要截断上界放宽到 24 以完整保留指纹；升级路径与 401 行、台账三者同口径。

## 6. 测试策略（RED → GREEN）

| 用例文件 | 覆盖 |
|---------|------|
| `tests/insight/test_issue_3751_runtime_credential_rejects.py` | 指纹/维度键、写入字段、队满丢弃、窗口×存在期双口径、留存清理、DDL/索引/归属 |
| `tests/insight/test_issue_3751_credential_reject_alert.py` | 种子规则字段、平台多维求值、按 (fp,ip) 独立 firing、停掉后 resolved、`_pending` 清理 |
| `tests/runtime/test_issue_3751_credential_reject_logging.py` | 两条 401 路径日志字段、落库一次、落库异常不影响 401、不含明文 token |
| `tests/deploy/test_issue_3751_alerts_yml.py` | `GrapeRuntimeCredentialRejectByReason` 存在且指标名/维度与计数器一致 |

## 7. 风险

| 风险 | 处理 |
|------|------|
| 新表在旧库缺失 → 告警求值抛错 | 采集与计数各自独立 try/except，只丢该项指标（#3750 同口径） |
| 恶意随机 rta_ token 刷高基数 | Prometheus 只按 reason；DB 侧留存 14 天 + 小时级清理 |
| 平台多维事件推送给全部飞书用户 | `notify_channels` 种子留空（只记录不推送），与现有平台规则一致 |
| 改 `evaluate_rules` 影响既有规则 | 仅 platform 分支增加「有时间维度就用维度」判断；无维度指标的规则走原 `global` 单维，行为不变 |