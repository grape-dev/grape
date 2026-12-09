# Issue #6189 待决策数值（pending-values）

落地来源：MR !3454（weekly-mys 1207g）架构守护第 2 轮复审 B2（Critical：数值未命中五源）。
登记规则：每条记录取值位置（文件:行）、当前工作值、定案所需证据；定案后本节保留定案记录，
代码注释同步更新并移除 `<undecided: …>` 占位。

## 待决策数值

- `GRAPE_BASELINE_PUSH_PROBE_TTL`（`src/domains/runtime/engine/repogit.py`
  `_baseline_probe_ttl_seconds()` 读取；原硬编码 `_BASELINE_PUSH_PROBE_TTL = 300.0` 于
  交付基线补推幂等缓存 `_baseline_probe_cache_get` 的过期判定）：
  基线补推幂等缓存的 TTL（秒），env 化后缺省/非法/非正 → 300。**300 为经验值**，
  未命中厂商文档/标准/实测/业务要求/既有记录五源，故只作 env 兜底并在此登记。
  <undecided: 需要交付间远端清空/重置事件的时间间隔分布（p50/p99）实测来收敛 TTL；
  定案后同步更新代码注释并移除占位>。

## 定案采集路径

在托管交付入口记录远端基线被清空/重置的相邻事件间隔，跑满一个完整交付周期后按
p50/p99 回填本节；env 侧保留为运维旋钮，代码内兜底值随定案收敛。
