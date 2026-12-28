# Pending Values — Issue #3086

All new observability dashboard / task-event env-driven limits are opt-in:
unset means unbounded / no truncation (no hidden default values). Production
deployment must set explicit values after measurement.

## GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/task_events.py` |
| 变量 | `GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT` |
| 代码默认 | `None`（未设=不限量，SQL 无 LIMIT） |
| 环境变量 | `GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT` |
| 五源状态 | `<undecided: 需要任务消息增量批量与轮询负载实测>` |
| 来源 | 原硬编码 `limit=500` |
| 待决策 | 需任务消息增量拉取批量与 SSE 轮询开销实测 |

## GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/task_events.py` |
| 变量 | `GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS` |
| 代码默认 | `None`（未设=不截断；stepName 固定为 `str(seq)`） |
| 环境变量 | `GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS` |
| 五源状态 | `<undecided: 需要任务消息 step 文本长度分布实测>` |
| 来源 | 原硬编码 `stepName[:100]` |
| 待决策 | 需任务 step 展示文本长度分布实测 |

## GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/task_events.py` |
| 变量 | `GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS` |
| 代码默认 | `None`（未设=不截断） |
| 环境变量 | `GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS` |
| 五源状态 | `<undecided: 需要工具入参异常串长度分布实测>` |
| 来源 | 原硬编码 `str(raw_input)[:2048]` |
| 待决策 | 需工具入参非 JSON 降级串长度分布实测 |

## GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/task_events.py` |
| 变量 | `GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS` |
| 代码默认 | `None`（未设=不截断） |
| 环境变量 | `GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS` |
| 五源状态 | `<undecided: 需要 reasoning/error/done 文本长度分布实测>` |
| 来源 | 原硬编码 `str(...)[:8192]` |
| 待决策 | 需 RAW 透传文本长度分布实测 |

## GRAPE_OBS_DASHBOARD_GENERATE_JOB_TTL_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/dashboard_generate.py` |
| 变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_TTL_SECONDS` |
| 代码默认 | `None`（未设=不按时间过期终态作业） |
| 环境变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_TTL_SECONDS` |
| 五源状态 | `<undecided: 需要单次 hermes 生成耗时分布与客户端轮询窗口实测>` |
| 来源 | 异步生成任务短生命周期登记 |
| 待决策 | 需生成耗时 P50/P95 与前端轮询窗口实测 |

## GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_ENTRIES

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/dashboard_generate.py` |
| 变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_ENTRIES` |
| 代码默认 | `None`（未设=每次提交前清空终态任务，进行中保留） |
| 环境变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_ENTRIES` |
| 五源状态 | `<undecided: 需要并发与提交速率实测>` |
| 来源 | 异步生成任务登记容量 |
| 待决策 | 需并发提交速率与可接受进程内保留量实测 |

## GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_RUNNING

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/dashboard_generate.py` |
| 变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_RUNNING` |
| 代码默认 | `None`（未设=串行执行，结构性最小并发 1） |
| 环境变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_RUNNING` |
| 五源状态 | `<undecided: 需要 hermes 并发能力与资源占用实测>` |
| 来源 | 异步生成执行并发上限 |
| 待决策 | 需 hermes 并发能力与资源占用实测 |

## GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_PENDING

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/dashboard_generate.py` |
| 变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_PENDING` |
| 代码默认 | `None`（未设=不排队，饱和返回 429） |
| 环境变量 | `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_PENDING` |
| 五源状态 | `<undecided: 需要真实提交速率与可接受排队时长实测>` |
| 来源 | 异步生成排队上限 |
| 待决策 | 需真实提交速率与可接受排队时长实测 |

## GRAPE_OBS_DASHBOARD_GENERATE_ERROR_MAX_CHARS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/insight/observability/dashboard_generate.py` |
| 变量 | `GRAPE_OBS_DASHBOARD_GENERATE_ERROR_MAX_CHARS` |
| 代码默认 | `None`（未设=不截断错误文本） |
| 环境变量 | `GRAPE_OBS_DASHBOARD_GENERATE_ERROR_MAX_CHARS` |
| 五源状态 | `<undecided: 需要网关/LLM 异常串长度分布实测>` |
| 来源 | 异步生成任务错误文本 |
| 待决策 | 需网关/LLM 异常串长度分布实测 |