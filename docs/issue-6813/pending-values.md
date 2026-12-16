# Pending Values — Issue #6813

## _PENDING_RECHECK_SWEEP_LIMIT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/cleanup.py` |
| 变量 | `_PENDING_RECHECK_SWEEP_LIMIT` |
| 代码默认 | `5`（条/轮） |
| 环境变量 | `GRAPE_PENDING_RECHECK_SWEEP_LIMIT` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「单次反查耗时 P95 + 清扫轮预算」测量。单轮限量用于把上游反查的墙钟开销
钉在清扫预算内，测量前保留默认 5 条。

## _PENDING_RECHECK_WINDOW_HOURS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/cleanup.py` |
| 变量 | `_PENDING_RECHECK_WINDOW_HOURS` |
| 代码默认 | `72`（小时） |
| 环境变量 | `GRAPE_PENDING_RECHECK_WINDOW_HOURS` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「待复核结案时延分布（PR 可见性恢复滞后 P50/P95）」测量。窗口外的记录保留为
历史（任务的 PR 可见性仍可在详情里查），测量前保留默认 72h。

## _PENDING_RECHECK_SCAN_LIMIT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/cleanup.py` |
| 变量 | `_PENDING_RECHECK_SCAN_LIMIT` |
| 代码默认 | `200`（条） |
| 环境变量 | `GRAPE_PENDING_RECHECK_SCAN_LIMIT` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「待复核结案积压量 P95」测量。SCAN LIMIT 是单轮 SQL 扫描的候选行上限，
应 >= _PENDING_RECHECK_SWEEP_LIMIT 且覆盖正常积压水位。测量前保留默认 200 条。

## DEFAULT_DELIVERY_VERIFY_ATTEMPTS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/delivery_verify.py` |
| 变量 | `DEFAULT_DELIVERY_VERIFY_ATTEMPTS` |
| 代码默认 | `2`（次） |
| 环境变量 | `GRAPE_DELIVERY_VERIFY_ATTEMPTS` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「交付核实超时的可接受墙钟 + 重试带来的命中收益」测量。超时是「查询未完成」
而非「无 PR」，重试给短暂网络抖动留余地；最坏耗时 ≈ 次数 × 超时，而超时默认
15s 本身亦为 `<undecided>`（`DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS`，独立登记于
下表）。测量前保留默认 2 次，env 非法值回退默认、低于下限按 1 次夹紧。

## DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/delivery_verify.py` |
| 变量 | `DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS` |
| 代码默认 | `15.0`（秒） |
| 环境变量 | `GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「托管平台大规模仓库的 PR 查询耗时分布」测量。超时是「查询未完成」而非
「无 PR」，单次尝试的墙钟上限用于不长时间占用收尾请求线程；测量前保留默认 15s，
env 非法值回退默认。
