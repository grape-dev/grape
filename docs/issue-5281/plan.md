# Issue #5281 方案设计（Plan）

## 1. 方案概述

在**收口层**（与具体引擎无关）建立**单一失败证据选择器**：

```
executor(done: error_frames)  ─┐
worker 上报(task_errors)      ─┼→ resolve_failure_message() → failure_info{message, error_source, progress}
事件 result（进度叙述）        ─┘
```

- 选择器按「一手证据 > 失败原因文本 > 通用退出口径」取值，落 `error_source`；
- `result_text` 只在**不像失败原因**时被移入 `progress`，绝不充当 `message`；
- 引擎差异由 `parse_output` 收敛为统一 error 帧，收口层不感知具体引擎。

## 2. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 优先级落点 | 引擎适配层 / 通用收口层 | 通用收口层 | 缺陷与引擎无关，只修 atomcode 会漏 hermes / aishell-dsh |
| 一手证据边界 | 从 errors 文本猜 / 上报侧显式标注 | 上报侧显式 `error_frames` | 合成条目（`exited rc=N`、遗言补采、超时文案）无法可靠与 error 帧区分；显式标注让边界确定 |
| 字段策略 | 覆盖 message / 新增字段 | message 改取真实错误 + 新增 `error_source`/`progress` | 兼容 #4448 / #4023 的字段语义与既有消费方 |
| 无证据时的兜底 | 复用 result / 通用口径 | 通用口径 + progress 保留叙述 | 「不静默复用 result」是 Spec 的风险缓解项 |

## 3. 改动面

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/agents/failure_info.py` | 新增 `ERROR_SOURCE_*` 枚举、`select_failure_evidence()`、`resolve_failure_message()`、`looks_like_failure_reason()`；`build/parse/finalize` 支持 `error_source`/`progress`；`failure_info_for_exit/for_stream` 接 `error_frames` |
| `src/domains/runtime/agents/executor.py` | 三处 `done` 装配上报 `error_frames`（正常收尾 / 超时收尾 / 进程超时空帧） |
| `src/domains/runtime/engine/direct_executor.py` | 取 `done.error_frames`，传给 `failure_info_for_stream` |
| `src/domains/runtime/engine/client.py` | `complete(..., task_errors=)`：v1/v2 上报同带一手帧 |
| `src/domains/runtime/routes/runtime.py` | `CompleteBody.task_errors` + v1/v2 透传 `finalize_by_stream_end` |
| `src/domains/runtime/engine/service.py` | `finalize_by_stream_end(..., task_errors=)` → `complete_task(..., task_errors=)` → `failure_info_for_exit(..., error_frames=)` |
| `src/domains/runtime/engine/agent.py` | `_do_report` 补报条目带上 `task_errors`；`exit!=0 但有文本` 分支把 error 帧随 complete 上报（原实现只拼进 cause 前缀即丢弃，正是 #5281 实例的断链点） |
| `src/domains/runtime/engine/worker_report_queue.py` | 补报重放同样透传 `task_errors` |
| `tests/runtime/test_issue_5281_failure_evidence.py` | 新增：优先级 / 解耦 / 来源标记 / 非超限回归 / 接线守卫 |

## 4. 与 #4953 / PR #2525 的接口约定

- #4953 负责「识别 + 降级链」，产出 `context_window_exceeded` 分类并随 error 帧/分类字段上报；
- 本单提供优先级槽位：分类一旦出现在 error 帧或 errors 条目中，自动落
  `error_source=engine_classified` 并成为 `message`；
- 两侧改动点不重叠（识别 vs 组装），合入顺序互不阻塞。

## 5. 兼容与回归

- `build_failure_info` 不传新参数时不产生 `error_source`/`progress`（既有结构零变化）；
- `fake_completion`（#3433）、`cause=` 标签（#4448）、`killed → terminated/ProcessKilled`
  行为逐一保留，并被 `tests/runtime/test_issue_5281_failure_evidence.py` 锁定；
- 无一手证据但 result 是失败原因文本（如「派发失败：引擎离线」）时仍作兜底原因，
  `error_source=process_exit`（#3433 口径）。

## 6. 风险

| 风险 | 缓解 |
|------|------|
| 与 #4953 合入顺序冲突 | 优先级槽位解耦，改动点不重叠 |
| 无帧时误把进度当错误 | 选择器缺证据即标 `process_exit` 并剔除叙述（`progress`） |
| 既有消费方依赖 message 文本 | 字段名与结构保持，仅改取值来源，回归用例锁定 |