# Issue #7397 待决策数值（pending-values）

落地来源：MR !4337 架构守护第 1 轮 B2（Critical）整改——head 6a0b3d127 审查发现
两处 TTL 数值无来源/无 env 覆盖，按仓库约定补五源注释 + `<undecided: …>` 占位
并在此登记，定案后回填代码注释与本文件，同时移除占位标记。

## 待决策数值

- `_DEFAULT_PR_HEAD_DEGRADED_TTL = 15.0`（`src/domains/runtime/vcs/pr_resync.py`，
  定义处，env `GRAPE_PR_RESYNC_DEGRADE_TTL` 可覆盖，默认保留现值 15；既有
  `GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL` 优先级更高）：
  <undecided: 需要降级触发频率与恢复后 head 回读延迟（p50/p95）实测来收敛
  （窗口过长把整窗派发压在滞后 head 上，过短放大 pulls.get 调用）>。
  当前 15.0 为临时工作值。

## 代登记（归属其它 issue）

- `_DIRECTED_WAKE_TTL_SECONDS = 30.0` 归属 **Issue #7400**（定向唤醒条目 TTL，
  定义于 `src/domains/runtime/engine/local_claimer.py`，env
  `GRAPE_LOCAL_CLAIMER_WAKE_TTL` 可覆盖，默认保留现值 30）。本仓无
  docs/issue-7400 目录，暂登记于此：
  <undecided: 需要 worker 心跳间隔分布（p99）与判死补偿触发频率实测来收敛
  （窗口过短心跳慢的 worker 错过唤醒，过长则条目在内存里滞留更久）>。
  当前 30.0 为临时工作值。

- `_DIRECTED_WAKE_CAPACITY = 4096` 归属 **Issue #7400**（定向唤醒表容量上限，
  定义于 `src/domains/runtime/engine/local_claimer.py`，env
  `GRAPE_DIRECTED_WAKE_CAPACITY` 可覆盖，默认保留现值 4096；超限按最旧优先
  真淘汰，即使未过期）。架构守护 MR !4337 第 2 轮 B2 Critical 整改新增，
  暂登记于此：
  <undecided: 需要注册引擎规模与判死补偿触发频率实测来收敛
  （容量过小正常唤醒被挤掉，过大则异常态滞留内存更多）>。
  当前 4096 为临时工作值。

- `_PROBE_DETAIL_ENV_MAX_CHARS = 1000` 归属 **Issue #7390**（degraded 取证
  明细 env 截断上限，定义于 `src/kernel/prompt_builder.py`，env
  `GRAPE_PROBE_DETAIL_ENV_MAX_CHARS` 可覆盖，默认保留现值 1000）。架构守护
  MR !4337 第 2 轮 B2 Critical 整改新增，暂登记于此：
  <undecided: 需要各下游 env 体量上限（含云沙箱限制）与典型明细长度分布
  实测来收敛（过大撑爆下游 env，过小截断到失去诊断价值）>。
  当前 1000 为临时工作值。
