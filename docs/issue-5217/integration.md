# Issue #5217 接入契约与消费方改动清单

## 结论：重判触发点与读取点均不在本仓

`grep -rn "api/vod\|step/classify/run\|output_hash\|fill_round\|A_classify" src/`（本分支）
无任何生产者。`step/classify/run`、`GET /api/vod/runs/{id}` 与 run/stage meta 的存储都在
**任务编排运行时（vod 服务）**内；本仓 `grape` 只提供共享组件。因此本 PR 的交付物是：

1. 唯一实现 `src/domains/runtime/engine/run_stage_meta.py`（本仓）；
2. 本文档：触发/落盘/读取三处的**接入契约 + 消费方改动清单 + 回归**；
3. `tests/runtime/test_issue_5217_run_stage_meta.py`。

不接下列改动，则生产不会在重判首拍置 running，Spec 验收仍不闭环。

## 公开契约（只依赖 `__all__` 列出的符号）

```python
from src.domains.runtime.engine.run_stage_meta import (
    begin_stage_round, finish_stage_round, expose_stage_meta,
    StageMetaFile, atomic_write_json, read_json,
    is_terminal_status, current_fill_round,
    STATUS_RUNNING, STATUS_SUCCESS, STATUS_FAILED, TERMINAL_STATUSES,
    FIELD_FILL_ROUND, FIELD_OUTPUT_HASH, FIELD_UPDATED_AT,
)
```

### 触发入口：`begin_stage_round(meta, *, now=None) -> dict` / `StageMetaFile.begin`

```python
meta = begin_stage_round(meta, now=None)
```

| 写入 | 值 |
|------|----|
| `status` / `state` | `running`（首拍即见运行中） |
| `fill_round` | 上一轮 + 1（旧 meta 缺省 0 → 1） |
| `output_hash` | `""`（本轮尚无产物；上一轮旧值不下发） |
| `prev_output_hash` / `prev_updated_at` | 内部字段，承接上一轮旧值，仅审计用 |
| `updated_at` / `started_at` | 本轮开始时间 |

### 落盘入口：`finish_stage_round(meta, *, status, output_hash, now=None, extra=None)`

```python
meta = finish_stage_round(meta, status="success", output_hash=<new_hash>, now=None)
atomic_write_json(meta_path, meta)   # 或用 StageMetaFile.finish 一步完成
```

- `status` 只接受 `success` / `failed`，其它值抛 `ValueError`（防止 running 被误写终态）；
- 终态 + 新 `output_hash` + `updated_at` 在**同一 dict** 内组装，由 `atomic_write_json`
  （同目录 tmp + `os.replace`）整体替换，读侧不会看到「终态 + 旧 hash」中间态；
- `fill_round` 保持 `begin` 写入的当前轮次不变。

### 读取入口：`expose_stage_meta(meta) -> dict` / `StageMetaFile.view()`

`GET /api/vod/runs/{id}` 组装 meta 时**必须**经过此函数（不要直接透传原始文件内容）：

| 规则 | 行为 |
|------|------|
| 非终态轮（含 running） | `output_hash` 强制 `""`，不复用上一轮产物 |
| 终态轮 | 返回落盘时的 `output_hash` |
| 内部字段 | `prev_output_hash` / `prev_updated_at` 不下发 |
| `fill_round` | 纯增量字段，始终输出（旧 meta 缺省 `0`），不破坏旧调用方 |
| 无 `status` 历史行 | 保留原 `output_hash`（无法判定轮次时不误清空） |

### 文件级读写器：`StageMetaFile(path)`

```python
store = StageMetaFile("<run>/<stage>/meta.json")
store.begin(now=None)                                  # 重判触发
store.finish(status="success", output_hash="<hash>")   # 产物落盘
view = store.view()                                    # 读取路由暴露
```

`begin` / `finish` 在进程内线程锁 + best-effort `fcntl` 文件锁内做「读-改-原子写」，
并发重判不丢 `fill_round` 增量。文件路径由调用方按运行时目录约定给出。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点（按职责定位） | 改动 |
|---|----------------------|------|
| 1 | `POST step/classify/run`（fill-empty 重判入口） | 在开始执行前调用 `begin_stage_round` 写该 stage meta（或用 `StageMetaFile.begin`），确保首拍 `status/state=running`、`fill_round+1`、旧 hash 隔离。 |
| 2 | 产物落盘（classify 结果写盘） | 用 `finish_stage_round`（终态 + 新 `output_hash` + `updated_at`）经 `atomic_write_json` 原子替换；禁止先写终态、后补 hash 的两步写。 |
| 3 | `GET /api/vod/runs/{id}` 组装 `A_classify.meta` | 经 `expose_stage_meta` / `StageMetaFile.view` 输出，保证 status 与 output_hash/updated_at 同轮一致。 |
| 4 | 响应契约 | 保留既有 `status` / `output_hash` / `updated_at` 字段语义；新增 `fill_round`（增量，可选）。 |
| 5 | 并发保护 | 若运行时已有 run 级锁，可继续复用之；`StageMetaFile` 自带进程内 + best-effort 跨进程锁，避免并发重判丢轮次。 |
| 6 | runbook（grape-skills，Out of Scope） | 服务端契约落地后，再在 `analysis-coding-classify` runbook 补「以 `fill_round` 递增 / `updated_at` 变化判本轮终态」说明。 |

## 向后兼容

- 旧调用方只读 `status` / `output_hash`：终态轮语义不变；重判期间原本会读到「上一轮
  success + 旧 hash」，接入后正确变为 `running` + 空 hash；
- 旧 meta 无 `fill_round`：`expose_stage_meta` 输出 `0`，不新增必填字段、不改变 JSON 结构；
- 无 `status` 的历史行：保持原 `output_hash` 输出，不被误清空。

## 回归

本仓（可直接执行）：

```bash
python3 -m pytest tests/runtime/test_issue_5217_run_stage_meta.py -q   # 19 passed
```

覆盖：重判首拍 running、无「终态 + 旧 hash」组合、终态 + 新 hash + updated_at 同轮、
多次重判 `fill_round` 单调递增、旧 meta/旧调用方向后兼容、原子读写与临时文件清理、
并发 begin 不丢轮次。

vod 侧验收：部署上述改动后，对一条已有终态的 classify stage 触发 fill-empty 重判，
确认 `POST step/classify/run` 后**第一次** `GET /api/vod/runs/{id}` 即见
`A_classify.meta.status=running` 且 `output_hash` 为空；落盘后一次性变为
`success/failed` + 新 `output_hash` + 新 `updated_at`；同一 run 重判多次
`fill_round` 依次 +1。