# Issue #4461 方案设计

## 1. 关键选型（对齐 Issue Spec）

| 决策 | 选择 | 理由 |
|---|---|---|
| 上报时机 | **实时逐轮为主 + 终态 drain 兜底**（不选收尾一次性批量） | 云沙箱远端短命：取消/超时/SIGKILL/沙箱 kill 后批量必丢；实时最多丢单轮，每任务用量条数很少 |
| 幂等键 | 服务端稳定键 `dedup_key={task_id}:{seq}`，`seq=stable_seq(source, model_key, turn)` | `llm_usage.record_usage` 已 UPSERT；同键重放只更新不新增 |
| 账本位置 | 优先事件直报；账本型引擎杀箱前导出 | 云沙箱 cwd/home 在沙箱内，主机读不到 `_hwcloud_log` / aishell 会话文件 |
| 模型回落 | 有真实模型才写 | 注册 API 读顶层 `rt["model"]`（→ `agent_runtimes.model_name`），不读 `runtime_info.model_name`；无来源不编造 |

## 2. 实现路径

### 2.1 `src/domains/runtime/engine/cloud_worker.py`

新增 `_CloudUsageReporter`（封装采集 + 上报，失败只记日志）：

- `feed_and_report(evt_type, data)`：`UsageCollector.feed()` 返回记录就立刻
  `client.report_usage(tid, payload)`；非 dict（aishell `"context usage ..."` 字符串）由
  `feed()` 的 dict 守卫丢弃 → 不落台账（语义隔离）。
- `payload(rec)`：**复用** `agent._usage_payload`（不做第二套字段归一）；记录无 `model`
  时用任务级 `_LLM_MODEL` 快照补齐（服务端按引擎 LLM 凭据解析下发的真实模型）。
- `export_ledgers(sandbox)`：杀箱前按 `UsageCollector.ledger_export_specs()` 用
  `sandbox.read_file_bytes(path)` 拉回账本字节 → `accept_exported()` 落本机镜像；
  导出失败**显式告警**（warning + task_messages），不静默记 0。沙箱 home 由
  `sandbox.get_home()` 提供（主机 `~` 与沙箱 home 不是同一目录）。
- `drain(session_id)`：`collector.finish()` 取结果，只补发未成功上报的记录
  （本地键 = `(source, model, turn)`，与服务端 dedup_key 同源）。

接线（`_cloud_execute_task`）：

- 事件循环内 `evt_type in ("usage","step_finish")` → `feed_and_report`（在 done/error
  分支之前，保证取消/超时路径已发生的轮次已上报）；
- `finally` 中**在 `_sandbox.kill()` 之前** `await wait_for(shield(_drain_usage()), 60)`：
  账本型引擎账本只在沙箱内，杀箱后不可达；`shield` 保证外部取消下仍有一次执行机会。

模板注册归因（配置回落路）：

- 模块级 `_engine_model_snapshot`（engine_type → `_LLM_MODEL` 快照），任务执行时
  `_remember_engine_model()` 记录；
- `_expand_templates()` 在**能解析出真实模型**时给注册条目补顶层 `model`，否则不写；
- `_refresh_templates()` 的 `_changed` 判定纳入 `model` 变化（否则模型学到后永不重注册）。

### 2.2 `src/domains/runtime/engine/usage_collect.py`

- `feed()` 返回本条记录（含单调 `turn`），供实时上报；契约向后兼容（原返回值 None）。
- `finish()` 口径：**直报优先（#727）→ 账本兜底（#4461）**
  - `_fed_records()`：按 `turn` 去重、全 0 记录不入账（与台账 0 值纪律一致）；
  - 账本读不到（云沙箱未导出）时返回 `_fed`，不假装 0；
  - 直报与账本是同一笔开销的两路观察，混用会双计，故互斥取一。
- 云沙箱账本支持：`sandbox_home`（路径按沙箱 home 推导）、`ledger_export_specs()`
  （hwcloud 日志 / aishell 会话文件）、`accept_exported()`（本机镜像）；
  aishell 解析新增 `session_file` 直指镜像文件。**不碰 `_cleanup`（#4151 边界）**。

### 2.3 `src/domains/runtime/agents/sandbox/backends/cubesandbox.py`

`read_file_bytes()` 改请求 SDK `files.read(path, format="bytes")`：SDK 默认 text 形态会
对二进制做 UTF-8 解码（zstd 会话账本会被替换字符污染），旧实现拿回的不是原文。
`format` 关键字不被支持时退回文本形态（旧 SDK 兼容）。

### 2.4 复用而非双实现

字段归一复用 `agent._usage_payload`；采集复用 `UsageCollector`；幂等复用服务端
`llm_usage.record_usage` / `stable_seq` / `dedup_key_for`。

## 3. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 沙箱账本无法导出 | 优先事件直报；账本引擎导出失败显式告警（带 task_id），不静默 |
| 重跑/重试双计 | 服务端 dedup_key + 单调 turn；drain 跳过已成功键；用例覆盖重放 |
| 远端网络抖动丢报 | 上报失败只记日志，终态 drain 同键补发（UPSERT 不翻倍） |
| 把上下文占用误当 token | 只接受含 token 字段 dict；用例固化 aishell 字符串不落账 |
| 模型编造 | 只用 usage 记录自带 model 或服务端 `_LLM_MODEL` 快照；无来源不写 |
| 沙箱按任务新建 → 账本偏移基线在主机为 0 | 云沙箱每任务一个新箱，导出账本即本次任务账本；hwcloud 仍保留长度回退守卫 |

## 4. 测试

- `tests/runtime/test_cloud_usage_report.py`（新增）：实时上报字段/轮次、model 补齐、
  `context usage` 字符串隔离、drain 补发与跳过、账本导出失败告警、模板注册 model。
- `tests/runtime/test_usage_collect_acp_feed.py`（新增）：`feed` 返回记录与单调 turn、
  直报优先/账本兜底、全 0 不入账、云沙箱账本导出解析、重放同键。
- 既有回归：`tests/insight/test_obs_llm_usage.py`、`tests/runtime/test_usage_dispatch.py`、
  `tests/runtime/test_cloud_worker.py`、`tests/runtime/test_cubesandbox.py` 等。