# 任务拆分：Issue #7163

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| T1 | 定位 pre-run 输入消费点与 `input_hash` 口径；确认 #6082 已提供登记/核验、未提供写入 | `src/domains/runtime/engine/run_input_artifact.py`、`docs/issue-6082` | ✅ |
| T2 | 输入沉淀：消费后原子写 `input.json`（临时文件 + `os.replace`）并登记 meta | `run_input_sink.sink_run_input` | ✅ |
| T3 | 大输入降级：超 `RUN_INPUT_MAX_INLINE_BYTES` 写确定性引用 + hash；无 source 的纯内容超限 fail-closed | `run_input_sink._write_payload` | ✅ |
| T4 | 读取侧统一：副本 → 引用 → `input_hash`/负载 hash 复算；仅真实缺失保留 `RunInputMissing` | `run_input_sink.load_run_input` | ✅ |
| T5 | 端到端用例：预跑 run → 执行器重跑退出码 0；大输入引用、引用源缺失/篡改、并发原子写 | `tests/runtime/test_issue_7163_run_input_sink.py` | ✅ |
| T6 | 回归：运行时相关测试全通过 | `tests/runtime` | ✅ |

## 边界
- 不改 clean 清洗算法；不动 run 目录之外的历史归档/清理策略。
- `input_hash` 恒为 `input.json` 字节 sha256（与 #6082 同口径）；负载 hash 另存
  `meta.input_content_sha256`。