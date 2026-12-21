# Issue #5030 Plan — 写侧权威值 + 读侧兜底 + 告警分级

## 方案
三层收敛，均不改变 #2395 的校验语义，只保证被校验的值有来源：

1. **写侧（直派）** `event_pipeline._create_direct_task`
   - 落库前解析 `_direct_event_type = evt["type"] or evt["event_type"]`；皆空且 `seq` 非空时
     调 `event_store.event_type_for_seq(seq)` 回查。落列即该值，并在创建日志带上。
   - `_create_failed_task`（失败快照 / 重派复用）同口径修复，duplicate 取键 `type` 的漏点。
   - `_enqueue_pipeline_task` 的 `_task_event_type` 改为双键读取。

2. **写侧（池化）** `service.enqueue_task`
   - 保持「调用方传入优先」；空值且 `event_seq` 非空时查 `events.event_type` 兜底，
     查不到/异常只 `log.warning` 并按空值继续（补偿逻辑不升级为任务失败）。
   - 兜底与直派/失败快照共用 `event_store.event_type_for_seq`（单一查询口径）。

3. **读侧（worker）** `agent._execute_task_impl`
   - 入口处 `_backfill_task_event_type(task)`：`task.event_type` 空 + `event_seq` 非 0 →
     回查并写回工作副本，`log.info` 标注 `seq -> 值（原值为空）`；失败只记日志。
   - 位置在 cwd 解析后的第一段，早于 chat 身份判定（`event_type == "chat"`）与
     `stream_runtime` 注入。
   - **远端 worker 拓扑**（PR 架构复审 F2）：远端无 MySQL、本地 sqlite 的 `events` 为空表，
     进程内回填可能恒空。`service.claim` / `claim_by_tag` 在控制面按 `event_seq` 回查
     `events.event_type` 并注入响应 task dict（不落库），worker 拿到非空值后无需本地查询。

4. **契约分级** `executor._apply_runtime_env_contract`
   - 新增 `_RUNTIME_CONTRACT_NOT_APPLICABLE_ENV = (GRAPE_ISSUE_ID,)`。
   - 不适用判定（正向证据，避免把真缺失静默）：
     - `GRAPE_ISSUE_ID`：PR 域任务（有 `PR_NUMBER` 无 `ISSUE_NUMBER`）或卡片行解析为空。
     - `GRAPE_WORK_BRANCH` 的缺失/不一致由声明一致性校验显式告警并以声明为准补齐（与
       `_injected_wb`/`_declared_wb` 三分支同一语义，不属适用性降级面）。
   - 不适用变量打 `debug`、不进缺失计数；另记独立结构化计数
     `record_runtime_env_contract_not_applicable(backend, agent_type, var)`（F1：
     「不适用」与「真缺失」在监控上可区分，日志等级 ≥ INFO 时不丢观测面）。
   - `_record_contract_missing` 只按 `missing`（真缺失）判定「连续三变量全缺」ERROR。
   - WARNING 文案追加 `seq=<seq>, issue=<num|->, backend=<name>`。
   - `event_seq` 由 `agent._execute_task_impl` / `direct_executor` 经 `stream_runtime`
     → `stream_agent` → `_stream_agent_impl` / `_stream_acp` 透传（默认 0，兼容旧调用方）。

## 风险与缓解
| 风险 | 缓解 |
|------|------|
| 存量任务 `event_seq` 指向的事件已清理 | 回填失败只记日志不阻断；契约检查仍保留该变量（真缺失仍 WARNING） |
| 远端 worker 本地 `events` 不可读 | 控制面 claim/claim_by_tag 响应下发回填后的 `event_type`；单测覆盖该拓扑 |
| `enqueue_task` 增加单条索引查询 | 仅空值分支触发，批量入队行为不变 |
| 分级把真缺失静默 | 仅两个条件变量、且需正向证据；`DEVOPS_EVENT_TYPE`/`ACCOUNT`/仓库三元组仍 WARNING |
| 读侧回填影响 `event_type == "chat"` 判定 | 回填只在空值时发生（chat 任务行本就有值），单测覆盖 |

## 测试
`tests/runtime/test_issue_5030_event_type_backfill.py`（19 例）：直派落库真实 event_type /
双键 / seq 兜底；`enqueue_task` 兜底、显式优先、查询失败不阻断；worker 回填 + 日志 +
契约值；`event_type_for_seq`；claim 响应回填（远端拓扑）；PR 伪卡片与无场景分支不告警、
不适用独立计数、必知量缺失仍告警带上下文。

`tests/runtime/test_issue_3905_env_contract_completion.py` 两处断言随分级口径更新。