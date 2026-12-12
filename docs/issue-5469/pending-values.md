# Issue #5469 待决策数值（pending-values）

落地来源：MR !3383（weekly-mys batch into dev）架构守护 B2 Critical——
「巡检收敛三常量为无来源数值」。登记规则同 docs/issue-5347/pending-values.md：
每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后本节保留
定案记录，代码注释同步更新。

## 待决策数值

以下三值归属 binding_health 模块（Issue #5512 引入，Issue #6683 语义重定义，
本 MR 批次伞 Issue #5469 一族），已 env 化（`BINDING_SWEEP_ALERT_WINDOW` /
`BINDING_SWEEP_ALERT_TTL` / `BINDING_SWEEP_MAX_KEYS`，越界回落默认）：

- `_SWEEP_ALERT_WINDOW = 300`（`src/domains/runtime/engine/binding_health.py`，
  `sweep_alert_window()` 定义处）：
  #6683 起语义改为「同键最短重述间隔 = max(配置值, 巡检间隔)」，并由
  `_silence_seconds() = max(_SWEEP_SILENCE_SECONDS, sweep_alert_window())`
  接入 emit 判定（不再是无消费点的死函数）；实际重述主要由 24h 静默决定，
  窗口仅抬升下限。
  <undecided: 需要巡检告警频次与告警重复率测量（重述间隔的抑制收益
  vs 新事件被延迟暴露的时延）>。当前 300s 为临时工程占位（非 measured 值），
  上界 3600 同为工程占位。
- `_SWEEP_ALERT_TTL = 86400`（同上，`sweep_alert_ttl()` 定义处）：
  #6683 起默认 3600→86400（对齐 24h 同键静默期），语义改为「淘汰前同键
  静默驻留时长」，上界放宽至 604800。
  <undecided: 需要 (repo, scene, agent) 组合规模分布与巡检状态驻留内存的
  测量定案>。
- `_SWEEP_MAX_KEYS = 512`（同上，`sweep_max_keys()` 定义处）：
  #6683 起容量淘汰的键降级为影子记录（保留 phase/first_seen/last_emit），
  重建键继承先前 last_emit 续算静默，不再因淘汰按「首见」重发。
  <undecided: 需要同刻活跃 (repo, scene, agent) 组合数分布（P95/最大值）
  定案>。当前 512 为临时工程占位，上界 8192 同为工程占位。
