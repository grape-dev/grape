# Issue #6009 待决策数值（pending-values）

落地来源：MR !3454（weekly-mys 1207g）架构守护第 3 轮复审定案 C-2
（Critical：公共池模型瞬时失败退避基数/上限未登记）。
登记规则：每条记录取值位置（文件:行）、当前工作值、定案所需证据；定案后本节保留定案记录，
代码注释同步更新并移除 `<undecided: …>` 占位。

## 待决策数值

- `GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE`（`src/domains/runtime/agents/executor.py`
  `_model_retry_backoff_base()` 读取；原硬编码退避基数 `2 ** (_ra - 1)` 于 #6009
  瞬时失败有限退避重试的间隔计算 `_delay = min(2 ** (_ra - 1), 8)`）：
  退避指数基数，env 化后缺省/非法/<1 → 2。**2 为经验值**，未命中五源，故只作 env 兜底并在此登记。
  <undecided: 需要公共池上游瞬时失败恢复时间的分布实测来收敛退避基数；定案后同步更新代码注释并移除占位>。
- `GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX`（同上 `_model_retry_backoff_max()` 读取；
  原硬编码上限 8s）：退避间隔上限（秒），env 化后缺省/非法/<=0 → 8。**8 为经验值**
  （直觉上防止 chat 侧感知长时间卡顿），未命中五源，故只作 env 兜底并在此登记。
  <undecided: 需要公共池上游瞬时失败恢复时间的分布实测（p50/p99）来收敛上限；定案后同步更新代码注释并移除占位>。

## 定案采集路径

在 `log_failure(source="executor_retry")` 落库记录上，统计上游瞬时失败（timeout/network
两类 retryable）从发生到下一次重试即恢复的时间分布，跑满一个完整交付周期后按 p50/p99
回填本节；env 侧保留为运维旋钮，代码内兜底值随定案收敛。
