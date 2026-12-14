# Issue #6742 待定数值登记（架构守卫 B2 口径）

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成"最终值"；改值前先补测量。

| 常量 / 阈值 | 位置 | 当前值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GSB_WRITE_AMBIGUOUS_ALERT_THRESHOLD` | `src/domains/insight/observability/alerts.py`（seed `gsb_write_ambiguous_repeat`）+ `deploy/alerts.yml`（`GrapeGsbWriteAmbiguous`） | 10 次/10min 窗口 | `<undecided>` | GSB 写歧义的生产基线频率与告警信噪比实测（当前 10 次/10 分钟为工程占位值，需上线后按首个观察周期回填） |
| `GSB_WRITE_AMBIGUOUS_ALERT_FOR` | `src/domains/insight/observability/alerts.py`（seed `gsb_write_ambiguous_brownout` `for_sec=300`）+ `deploy/alerts.yml`（`GrapeGsbWriteAmbiguousBrownout` `for: 5m`） | 5m（brownout），0（basic） | `<undecided>` | brownout 持续窗口的合理去抖时长需跨实例写歧义持续时间分布实测；当前 5m 为工程占位值 |

## 说明

- 两条告警的 threshold/window/for 已在 seed 规则（`alerts.py`）与 `deploy/alerts.yml` 间对齐：
  seed 为单一数值源，YAML 规则与之一致。
- 阈值只登记、不假装有依据：上线后以首个观察周期的「写歧义事件 / 触发次数」比值回填。
