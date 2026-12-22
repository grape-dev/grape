# Spec: Issue #7163 — 引擎预跑 clean 后未在 run 根沉淀 input.json，独立执行器重跑 exit 3

> Target Branch: weekly-mys
> 来源：Issue [issue agent] Spec 评论（评级 ready），本文件为仓内存档同步。

## Objective
引擎 pre-run（`step/start` → `clean`）消费输入后，把该输入以可复算形态沉淀到
`<run_root>/<run_id>/input.json`，使独立执行器（clean-coding）对同一 run 幂等重跑
不再因输入缺失退出码 3。

## Scope
### In Scope
- pre-run 消费输入后原子写入 run 根 `input.json`（临时文件 + `os.replace`）。
- 输入超阈值时落确定性引用（`source` + `sha256` + `size` + 算法），读取侧按引用解析。
- 读取侧统一「全量副本 → 引用 → `input_hash` 复算校验」；只有真实输入缺失保留退出码 3，
  引用损坏/源缺失/哈希不一致使用可区分的错误码。
- 新增端到端用例：预跑 run → 独立执行器直接重跑退出码 0；覆盖大输入引用与原子写并发。

### Out of Scope
- clean 清洗算法与 `01_clean/out.json` 内容。
- run 目录之外的历史 run 归档/清理策略。

## Technical Approach
本仓（`grape`）是平台服务端 API 与 runtime 域实现；`step/start`、run 目录落盘与
clean-coding 执行器在任务编排运行时（vod 服务）内。与 #5217 / #6082 / #4827 同一接入边界，
本仓交付唯一共享实现 + 接入契约 + 回归：

1. `src/domains/runtime/engine/run_input_sink.py`：
   - `sink_run_input`：写 `input.json`（全量副本或确定性引用）并复用 #6082 的
     `register_input_artifact` 回填 `meta.input_hash` / `artifacts.json`；
   - `load_run_input`：解析副本/引用负载并复算校验。
2. `docs/issue-7163/integration.md`：vod 侧落盘点、读取点改动清单。
3. `tests/runtime/test_issue_7163_run_input_sink.py`：预跑→重跑、大输入引用、并发原子写。

### 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 沉淀形态 | 小输入全量副本；超阈值确定性引用 | 兼顾可复算与磁盘/IO |
| `input_hash` 口径 | 恒为 `input.json` 字节的 sha256 | 与 #6082 artifact 记录同口径，两种形态一致可复算 |
| 负载哈希 | `meta.input_content_sha256`（两种形态都写） | 引用形态不丢原始输入 hash |
| 写入方式 | 同目录临时文件 + `os.replace` + fsync | 读侧不见半写文件 |
| 错误语义 | 缺失 = `RunInputMissing`；其余引用/哈希错误独立 code | 仅真实缺失保留原退出码 |

## Acceptance Criteria
- [x] 预跑后 `<run_root>/<run_id>/input.json` 存在，`meta.input_hash` 可复算通过。
- [x] 共享契约已验证（本仓 `_executor_exit` 镜像覆盖重跑退出码 0）；执行器接入待 vod。
- [x] 大输入引用形态可解析且 hash 校验通过；源缺失/篡改给出可区分错误。
- [x] 新增端到端用例覆盖上述路径（含并发原子写）。
- [x] 相关运行时测试回归通过。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 大输入复制 IO | Med | 超阈值改引用，`RUN_INPUT_MAX_INLINE_BYTES` 可调 |
| 引用源失效 | Med | 引用带 `sha256`，读取失败给明确错误码 |
| 并发 run 冲突 | Low | 按 run_id 隔离目录 + 原子替换 + #6082 内置路径锁 |