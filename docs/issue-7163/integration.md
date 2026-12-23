# Issue #7163 接入契约与消费方改动清单

## 结论：pre-run 落盘点与 clean-coding 执行器都不在本仓

本仓（`grape`）是平台服务端 API 与 runtime 域实现；`step/start` / `step/{stage}/run`、
`runs/<id>/` 落盘以及 clean-coding 执行器都在任务编排运行时（vod 服务）内——与
Issue #5217（run stage meta）、#6082（run input artifact）、#4827（engine lifecycle）
同一接入边界。本 PR 的交付物是**唯一共享实现 + 接入契约 + run 级回归**，由 vod 服务在
pre-run 收尾与 clean-coding 入口复用；不在本仓新增公开路由。

> **跨仓交付声明**：本 PR 交付共享组件 + 接入契约 + 本仓回归，**不等于修复 #7163 生产缺陷**。
> vod 侧落盘与读取两处接入属另一个仓库；vod 侧接入 PR 合入并部署后，才可宣称生产已修复。

## 公开契约

```python
from src.domains.runtime.engine.run_input_sink import (
    sink_run_input, load_run_input,
    RunInputSinkError, RunInputTooLarge, RunInputReferenceInvalid,
    RunInputReferenceSourceMissing, RunInputHashMismatch,
    DEFAULT_MAX_INLINE_BYTES, MAX_INLINE_ENV,
    FORM_COPY, FORM_REFERENCE,
)
from src.domains.runtime.engine.run_input_artifact import RunInputMissing
```

### 落盘：`sink_run_input(run_dir, *, source_path=None, content=None, max_inline_bytes=None, stage="input", now=None)`

pre-run 消费输入后调用一次（`source_path` 与 `content` 二选一）：

| 条件 | 写入 `input.json` |
|------|------------------|
| 负载 ≤ 内联阈值（默认 `RUN_INPUT_MAX_INLINE_BYTES=1048576`） | 原始字节全量副本 |
| 负载 > 阈值且给 `source_path` | 确定性引用文档（含 `source`/`sha256`/`size`/`algorithm`） |
| 负载 > 阈值但只有 `content` | `RunInputTooLarge`（无稳定 source，fail-closed） |

写后调用 `register_input_artifact`：

- `meta.input_hash` = `input.json` 字节 sha256（副本与引用同口径）；
- `meta.input_form` = `copy` / `reference`；
- `meta.input_content_sha256` = 负载（原始输入）sha256；
- `meta.input_ref_source` = 引用形态的源绝对路径；
- `artifacts.json` 幂等登记 `stage/path`。

### 读取：`load_run_input(run_dir)`

| 场景 | 行为 |
|------|------|
| 无 `input.json` | `RunInputMissing`（**保留执行器原退出码 3**） |
| 全量副本 | 返回原始字节，复算 `input.json` hash 对比 `meta.input_hash` |
| 引用形态 | 解析 `source` 读取负载，校验 `size` + `sha256`，再复算 `input.json` hash |
| 引用源缺失 | `RunInputReferenceSourceMissing`（独立 code，不得映射为 3） |
| 引用结构非法 | `RunInputReferenceInvalid` |
| 哈希不一致 | `RunInputHashMismatch` |
| 存量 run（无 meta.input_hash） | 仍可读取，`hash_match=None`（不可验但不阻断重跑） |

返回字段：`form` / `source` / `bytes` / `text` / `size` / `input_hash` /
`artifact_sha256` / `content_sha256` / `reference_sha256` / `hash_match`。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点 | 改动 |
|---|--------|------|
| 1 | pre-run `step/start` → clean 消费输入后的收尾点 | 调用 `sink_run_input(task_dir, source_path=<本轮消费的输入文件>)`；登记失败按沉淀失败处理（fail-closed）。 |
| 2 | clean-coding 独立执行器输入入口 | 用 `load_run_input(task_dir)` 取代直接 `open(input.json)`；仅捕获 `RunInputMissing` → 原退出码 3。 |
| 3 | 其余错误映射 | `RunInputReferenceSourceMissing` / `RunInputReferenceInvalid` / `RunInputHashMismatch` 用各自 code 报错，不得当成输入缺失。 |
| 4 | 并发 | 复用 `sink_run_input` 的原子替换与 #6082 内置路径锁；按 run_id 隔离目录。 |

### 执行器入口示例（vod 侧照抄）

```python
from src.domains.runtime.engine.run_input_artifact import RunInputMissing
from src.domains.runtime.engine.run_input_sink import load_run_input

try:
    payload = load_run_input(task_dir)["bytes"]
except RunInputMissing:
    sys.exit(3)          # 真实输入缺失：保留原退出码
```

## 本仓验收命令

```bash
python3 -m pytest tests/runtime/test_issue_7163_run_input_sink.py -q
python3 -m pytest tests/runtime/test_issue_6082_run_input_artifact.py -q
```