# Issue #5222 方案设计：最后工具调用 / 最后有效进展指标 + 无进展判据

## 1. seq=151404 静默根因定位（验收 ①）

### 1.1 时间线

| 时刻 (Z) | 事件 |
|---------|------|
| 06:45:26 | 任务 `t_dced35fac340` claim，`started_at=06:45:26Z` |
| 06:48:56–06:49:01 | agent_logs 最后一批 reasoning 输出 |
| 06:49:01 → 06:59:17 | 执行流零事件（reasoning / text / tool_use 全部没有） |
| 06:59:17 | sweeper 判 `NO_PROGRESS_REQUEUE`（`silent_sec=831` / `threshold=600`） |
| 06:59:24 | 重派后新会话 `ses_dcf992ddeffeCe0TTjQaJMtUDZ` 起跑，产出恢复 |

### 1.2 代码路径

执行流只有一个写入链路，逐段落点：

```
codearts CLI（ACP child, stdout session/update）
  → src/domains/runtime/agents/codearts_acp.py::stream_execute        # 逐条解析 NDJSON/ACP 通知
  → src/domains/runtime/engine/executor.py::_stream_acp               # 事件收口/脱敏
  → src/domains/runtime/engine/agent.py::_execute_task_impl           # 批量(50 条 / 500ms) + 逐步日志
  → client.report_messages → src/domains/runtime/engine/service.py::report_messages
  → task_messages（sweeper 唯一判据来源）
```

### 1.3 三类候选根因的排除过程

| 候选 | 观测特征 | 本次证据 | 结论 |
|------|---------|---------|------|
| (a) 模型流中断：ACP 侧不再收到 session/update，且不产生 error 事件 | 零事件、无异常、任务仍 running | 06:49:01 后 task_messages/agent_logs 零事件，任务未报错；重派后同一 worker 立刻恢复 | **根因** |
| (b) 子进程挂起（长工具执行） | 必有前置 `tool_use`（hang 在工具里） | 该窗口**全程无 tool_use**（`last_tool_call_sec` 为空） | 排除 |
| (c) worker 上报链路停滞 | 本地仍有事件、服务端无消息 | agent_logs 与 task_messages 来自同一事件流，二者同时归零；且重派后同一运行时立即可上报 | 排除（本次变更后由 worker 侧 `[progress]` 日志可直接区分，见 §2.4） |

**结论**：`seq=151404` 是「模型流中断」——ACP 子进程在 06:49:01 之后既无 `session/update`
也无 `error` 事件，worker 与上报链路正常。旧判据只看「最后活动时间」，无法把它和
「reasoning 空转」区分，只能按 600s 一刀切重派；本次重派恰好恢复了任务，但重试额度
（attempt/limit=1/1）耗尽后同类事件会直接判失败。

## 2. 方案

### 2.1 指标（验收 ②）

`liveness.py` 定义事件分类单一来源（worker 侧流事件类型与 server 侧 `task_messages.type`
是同一套字符串）：

- `REASONING_EVENT_TYPES = {reasoning}`
- `TOOL_CALL_EVENT_TYPES = {tool_use, tool_result, tool_finish}`
- `MESSAGE_EVENT_TYPES = {text}`
- `EFFECTIVE_PROGRESS_EVENT_TYPES = TOOL_CALL ∪ MESSAGE`（**不含** reasoning / step_start / step_finish）

四类时间戳由 `task_activity.progress_timestamps()` 从 `task_messages` 读（索引列 `task_id`
过滤，SQL 内不对时间列做函数运算，遵循 #1495 约定）：

| 字段 | 来源 | 语义 |
|------|------|------|
| `last_activity_at` / `last_activity_sec` | 任意事件最新一条 | 「reasoning 空转」诊断信号，**不参与判死** |
| `last_tool_call_at` / `last_tool_call_sec` | tool_use/tool_result/tool_finish | 工具心跳是否还在 |
| `last_reasoning_at` / `last_reasoning_sec` | reasoning | 推理是否还在输出 |
| `last_effective_progress_at` / `last_effective_progress_sec` | 工具心跳 + 消息产出 | **判死依据**（缺失时用 `started_at` 计时） |

### 2.2 判据（`liveness.classify_progress`，任务侧/事件侧同源）

```
有效进展年龄 = now - (last_effective_progress_at or started_at)
1) 有效进展年龄 < 阈值                        → progress           （不动作）
2) reasoning 仍在窗内输出 且 年龄 < 豁免上限   → reasoning_idle     （只诊断，不判死）
3) reasoning 仍在窗内输出 但 年龄 ≥ 豁免上限   → stalled / reasoning_idle_exhausted
4) 无任何进展数据                              → stalled / no_progress_data
5) 执行流也超窗                                → stalled / stream_silent
6) 有非进展心跳（step_start/step_finish）在窗内 → stalled / engine_heartbeat_without_progress
```

- 阈值 = 任务生效的 `no_progress_timeout_sec`（默认 600s，per-skill/per-repo/任务 env 可覆盖），
  不新增第二把尺子；
- 豁免上限 = `max(阈值 × 3, env NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS)`，默认 1800s @600s 阈值；
  低于阈值不接受。上限只影响任务侧 `reasoning_idle`/`reasoning_held` 诊断与事件侧回收，
  不关闭任务侧 `reasoning_active` 豁免。

### 2.2.1 数值登记（架构守护 B2 五源闸门）

**Numerical Recommendation: `reasoning 豁免倍率`（`_REASONING_EXEMPTION_MAX_FACTOR`）**

- Proposed value：`3×阈值`（600s 阈值 → 1800s 上限）
- Kind of value：Calculated from other sourced values（从实测轨迹推导的策略上界）
- Technical source：seq=151404 轨迹回放（spec §1 时间线）——该 reasoning-only 轨迹在起跑后
  215s 处流中断、831s 时被判死；生产尚未观测到 >1800s 的健康 reasoning-only 连续输出
  （empirical：仅此一条轨迹入库）。
- Calculation：`3 × 600s 阈值 = 1800s` ≥ 观测到的最长健康 reasoning 段（215s）的 8 倍余量；
  同时 < 2× no_progress 超时重派上限叠加窗，保证事件侧豁免不会把重派周期拖穿
  （任务侧 reasoning 流式即不重派，不受该周期约束）。
- Risk if set lower（×2=1200s）：任务侧更早从 `reasoning_idle` 转 `reasoning_held` 诊断
  （#6726 起不重派），事件侧更早回收 reasoning-only 执行，长推理事件可能被提前回收；
- Risk if set higher（×5=3000s）：模型流真中断时事件侧最长挂 50 分钟才回收，僵尸事件堆积。
- Confidence：**provisional**——<undecided: 需 reasoning-only 任务 p95 实测分布替换为实测档位；
  env `NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS` 提供整体抬升/规整出口。

**Numerical Recommendation: `_PROGRESS_PROBE_ROWS`（时间戳回看行数）**

- Proposed value：`20 行`
- Kind of value：Business requirement（脏行容错下限，非实测）
- Technical source：`_latest_epoch_of` 单类 `LIMIT 1` 会被一条 created_at 不可解析的脏行打成
  None（progress 永远观测不到 → 任务按「无数据」判死）。20 = 单类窗口内典型消息量上界
  （工具调用类在 600s 窗内实际个位数）+ 一条脏行仍可跳过继续解析。
- Risk if set lower（1）：单条脏行 = 整类时间戳丢失 → 误判 stalled；
- Risk if set higher（100+）：每任务每类多扫描无效行，sweeper 批量扫描期拉长 db_lock 临界区。
- Confidence：provisional；同类消息窗口内本就稀少，20 已有 4 倍余量。

### 2.3 消费方

- 任务侧 `scheduler._sweep_no_progress_tasks`：`progress` 且未命中重复步 → 跳过；
  `reasoning_active=true` 为唯一豁免 → 写一次 `NO_PROGRESS_REASONING_IDLE`（窗内）或
  `NO_PROGRESS_REASONING_HELD`（超上限）诊断，不重派/不耗尽/不判死，收口交给任务总时长预算
  （`progress` 命中重复步时同样只诊断）；其余（`stalled` 且无 reasoning 流，或 `progress`
  命中重复步但无 reasoning 流）→ 原重派/收口路径，诊断追加四类时间戳与 `progress_verdict` /
  `stall_kind`（**追加式**，既有 `silent_sec`/`threshold`/`reason` 键不变）。
- 事件侧 `cleanup._pending_self_report_live_seqs`：由「最新一条消息 < 窗口」改为同一
  `classify_progress`（阈值取活跃窗）。语义变化：reasoning-only 执行由「无限豁免」变为
  「有界豁免」，超上限后事件可回收。
- 健康分 `health_scorer._stall_stats`：透出 `stall_requeues_recent` / `stall_finalized_recent`
  （观测维度，不改 `health_score`/`is_healthy` 语义——健康分参与派发过滤，语义变更风险超本单范围）。

### 2.4 worker 侧采集（验收 ②/①证据）

`engine/agent.py::_execute_task_impl` 流消费循环对每条事件喂 `liveness.ProgressProbe`：

- 采集 `last_tool_call_at` / `last_effective_progress_at`（进程内视图，与 server 侧同一
  `classify_progress` 结论）；
- 跨窗时打 `[progress]<前缀> verdict=... kind=... no_effective_progress=..s last_tool_call=..s
  last_reasoning=..s tool_calls=..` WARNING（同结论每窗至多一条，不刷屏）；
- 流异常退出时再打一条 snapshot。

这行日志就是区分 (a) 模型流中断与 (c) 上报链路停滞的直接证据：本地有 `[progress]` 行而服务端
`task_messages` 空白 ⇒ 上报停滞；两侧同时空白 ⇒ 引擎未产出。

### 2.5 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 判死依据 | 最后活动 / 最后有效进展 | 最后有效进展 | 最后活动无法区分 reasoning 空转与卡死（本单成因） |
| reasoning | 计入进展 / 单独信号 | 单独信号（流式即存活） | 保留可观测性；任务侧不重派，收口交给任务总时长预算（#6726），事件侧仍有界豁免 |
| 阈值来源 | 新增配置 / 复用现有 | 复用 `no_progress_timeout_sec` + `PENDING_STREAM_ACTIVE_WINDOW_SECONDS` | 避免 #1071「两处各写一份」再分叉 |
| 判定实现位置 | sweeper 各自实现 / liveness 单点 | `liveness.classify_progress` | 任务侧 + 事件侧 + worker 探针共用同一函数 |
| 健康分 | 参与计分 / 仅透出 | 仅透出 | 计分影响派发过滤，改语义风险高 |

## 3. 风险与回滚

| 风险 | 缓解 |
|------|------|
| 放宽后真实卡死检出变慢 | 双重判据：有效进展超窗与指纹重复（#3741）并列；指纹重复步在 reasoning 仍流式时让位任务总时长预算，无 reasoning 流时仍按重派上限收口；回放用例验证检出时延 |
| 事件类型分类不准 | 只把明确产生副作用/产出的动作计为进展；`TestProgressTimestamps` 覆盖各类型 |
| 两侧判据再分叉 | 判定函数单一（`classify_progress`），窗口单一（`liveness`），调用方不得写 `< window` |
| 回滚 | `no_progress_enabled=false` 恢复「只诊断不动任务」；豁免上限 env 可调低至阈值（任务侧 `reasoning_active` 仍免重派、诊断转 `reasoning_held`，事件侧更早回收） |

## 4. 测试

`tests/runtime/test_issue_5222_progress_signal.py`（27 例）：

- `TestClassifyProgress`：三态 + 四种 stalled 细分 + 豁免上限（env 覆盖、低于阈值下限）；
- `TestProgressTimestamps`：四类时间戳、reasoning/step_* 不计入进展、事件分类单一来源；
- `TestStreamActive`：窗口边界；
- `TestSweepJudge`：真静默仍重派 / 持续 reasoning 不重派 / 超豁免转 HELD 不重派 /
  工具心跳即进展 / 关闭开关时只留 DISABLED；
- `TestReplay151404`：轨迹回放（真静默 → `stream_silent`；反事实持续 reasoning → 不重派）；
- `TestEventSideSharesJudge`：事件侧四态；
- `TestProgressProbe`：worker 侧三态与日志。