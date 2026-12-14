# Issue #6677 待定数值登记（架构守卫 B2 口径）

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成"最终值"；改值前先补测量。

| 常量 / 阈值 | 位置 | 当前值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GrapeCredentialHealthDegraded.expr` 触发阈值 | `deploy/alerts.yml` | `increase(...{health=~"expired\|denied"}[10m]) >= 3`，`for: 5m` | `<undecided>` | 生产凭据失效事件分布 + 告警信噪比实测（多少仓同时失效才算事故；当前 3 次/10 分钟是占位值，上线后按首个周期回填） |
| 指标语义「观测次数」而非「凭据数」 | `src/domains/mgmt/user/credential_health.py`（`_record_health_metric` 两个调用点） | 每次健康观测 +1（托管人 PAT 名下多仓批量投影会逐仓各计一次） | `<undecided>` | 需要运维确认告警口径按「观测频率」还是「凭据数」；当前按观测次数，`increase()` 窗口内多仓同源失效会放大计数（方向安全：只会更早告警） |
| `_BULK_IN_LIMIT` | `src/domains/insight/public/__init__.py`（`repo_credential_values_map`） | 500 个 repo_key/次 | `<undecided>` | 列表页单页仓数与 `IN` 列表的 P95 实测（沿用仓内既有 500 上限） |

## 说明

- 告警阈值只登记、不假装有依据：上线后以首个观察周期的「真失效事件 / 触发次数」比值回填。
- 「观测次数 vs 凭据数」是口径选择而非缺陷：托管人 PAT 服务于该账号名下所有仓，
  同一次失效会在每个仓的读取路径各观测一次；对告警是方向安全的（更早触发），
  但会高估受影响仓数。需要按凭据去重的口径时，再引入 `(provider, host_uid)` 维度的
  一次性计数，而不是改现有 label（label 不得引入用户名/凭据 id）。
