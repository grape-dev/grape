# Plan: Issue #6809

## 数据流

```
kernel watchdog（watchdog_scan 命中）
  → 采样 sink 回调（owner/held_s/depth/service/ts；sink 可注入，emit 全程 try/except；
     各进程的 30s 上报循环启动时注册）
  → insight metric_rollup 进程内累加器（按 10min 桶 × (owner, service) 收样本；
     5xx 计数器按 10min 桶 × 上游进程收 min/max 差分——mgmt/worker/event 由各自任务的
     30s 上报循环观测自身，insight 由告警轮观测自身；各进程各落一行，窗口桶保持上游维度）
  → 已闭桶 flush（上报循环每轮调；insight 告警轮同路径）→ grape_t_obs_incident_windows
    （只存聚合值：cnt / p95 / p99 / over(≥120s 次数)）
  → 联合判定（AND）→ obs_alert_events 单条 + grape_t_obs_incident_issues 台账（去重键唯一）
  → 6h 兜底扫描（每小时至多一次，且本轮无新告警族时）回扫台账空缺窗口
```

## 落点

| 文件 | 改动 |
|---|---|
| `src/kernel/db_lock_metrics.py` | `register_sample_sink()` + watchdog_scan 产结构化采样（默认无 sink = 零行为变化） |
| `src/domains/insight/observability/metric_rollup.py` | 桶累加器、flush、`lock_hold_windows` / `http_5xx_windows` 读接口（p95/p99 与样本同源回归） |
| `src/domains/insight/observability/alert_policy.py` | 纯函数：`joint_incident_hit` / `joint_dedup_key` + 阈值常量 |
| `src/api/server_tasks.py` | 30s 上报循环（mgmt / worker / event 任务组各挂一条）：上报本进程 5xx + 注册 db_lock 采样 sink |
| `src/domains/insight/observability/alerts.py` | 联合求值段 + 6h 兜底段挂入 evaluate_rules；种子规则 `db_lock_5xx_joint`（kind=joint，通用求值循环跳过） |
| `src/domains/insight/routes/observability.py` | `GET /api/obs/lock-hold`（owner/service/时间窗过滤） |
| `src/domains/insight/schema_ddl.py` + `migrations/incident_windows.py` + `db_setup` | 两张 `grape_t_obs_*` 表 DDL + 注册式迁移（新装 _NEW_TABLES / 存量 safe 迁移双轨） |

## 关键决策

- **聚合粒度**：窗口桶聚合，不落原始采样（持锁风暴期写入自放大）。
- **去重键**：`{bucket_start}|{first_upstream}`；台账表 UNIQUE 兜底 + 事件 (rule, dim) firing 唯一。
- **二次回放**：同桶再命中 → 台账 `replay_count` +1、事件只刷新 value/last_seen，不新建。
- **覆盖 issue 回填**：oncall 建单后 `register_incident_issue`（POST /api/obs/incident-issue）把链接写入台账并传播到同族（同上游、6h 窗口内）空链接行；联合告警/兜底建档时族内回查回填 `linked_issue`，告警 detail 附链接——避免重复建单。
- **阈值**：常量默认值（1k/10min、120s、3 次、6h），后续迭代再配置化。
- **兜底判定**：与联合段同口径，按 10min 桶跨上游合计过千才建档（同桶只一条，首个上游仅作标签）；规则停用时不建档。

## 提交切分（TDD 红绿）

1. `test`：联合告警 + 采样 + 查询失败测试（红）。
2. `feat`：时序采集 + 窗口桶 + 查询（绿）。
3. `feat`：联合告警 + 台账 + 6h 兜底 + 路由 + 迁移（绿）。
