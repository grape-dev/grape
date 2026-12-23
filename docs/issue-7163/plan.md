# 方案设计：Issue #7163

## 方案概述
在 `src/domains/runtime/engine/` 新增 `run_input_sink.py`，把「预跑输入沉淀」与
「执行器读取」收敛为一处口径，由 vod 运行时在 pre-run 收尾与 clean-coding 入口复用。
复用 #6082 的 `run_input_artifact`（登记 / meta 回填 / 原子写 / 路径安全），不重复实现。

## 交付物
| 文件 | 说明 |
|------|------|
| `src/domains/runtime/engine/run_input_sink.py` | 沉淀 + 读取唯一实现 |
| `docs/issue-7163/integration.md` | vod 侧接入契约 / 消费方改动清单 |
| `docs/issue-7163/spec.md` / `plan.md` / `task.md` | 需求 / 方案 / 拆分 |
| `docs/issue-7163/pending-values.md` | 内联阈值待决策登记 |
| `tests/runtime/test_issue_7163_run_input_sink.py` | 预跑→重跑 / 引用 / 并发回归 |

## run 目录约定
```
runs/<id>/
├── input.json          # 全量副本（原始字节）或确定性引用文档
├── meta.json           # input_hash（input.json 字节）/ input_form /
│                       #   input_content_sha256（负载 hash）/ input_ref_source（引用形态）
└── artifacts.json      # 复用 #6082：登记 (stage=input, path=input.json)
```

引用文档（`source` 为绝对路径）：
```json
{
  "__run_input_ref__": 1,
  "algorithm": "sha256",
  "sha256": "<payload sha256>",
  "size": 123456,
  "source": "/abs/path/to/consumed-input.json"
}
```
键排序 + 无时间戳 → 同一来源重复沉淀字节级一致。

## 处理流程
1. pre-run 消费输入后调用 `sink_run_input(run_dir, source_path=...)`（或已读入的
   `content=`）；≤ 内联阈值写全量副本，超阈值写引用；
2. 写完后 `register_input_artifact` 回填 `meta.input_hash` 与 `artifacts.json`；
3. clean-coding 入口调用 `load_run_input(run_dir)`：副本直接取字节，引用解析 source，
   复算 `input.json` 与负载 hash；
4. 只有 `RunInputMissing` 映射原退出码 3；引用源缺失/损坏/哈希不一致映射独立错误。

## 公共契约
```python
from src.domains.runtime.engine.run_input_sink import (
    sink_run_input, load_run_input,
    RunInputSinkError, RunInputTooLarge, RunInputReferenceInvalid,
    RunInputReferenceSourceMissing, RunInputHashMismatch,
    DEFAULT_MAX_INLINE_BYTES, MAX_INLINE_ENV,
    FORM_COPY, FORM_REFERENCE,
)
```

## 测试策略
- RED：预跑后直接重跑退出码 3（无 `input.json`）；
- GREEN：`sink_run_input` 后重跑退出码 0；大输入走引用并可解析；
- 守卫：真实缺失仍 3、引用源缺失/篡改不误报缺失、并发读写不见半写文件。