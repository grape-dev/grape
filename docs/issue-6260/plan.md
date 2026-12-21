# Issue #6260 方案设计：后台化命令结果可判读

## 背景

hwcloud CLI（openagent-go）的 shell 工具命令超过等待阈值后转为后台执行，返回
`[process: <id>] PID ...` 快照与 `stdout.log` / `stderr.log` / `exit.code` 三条路径，
快照 banner 的 status 形如 `running (PID n)` 或 `exited (code: 0)`。

#5300 已实现「等 exit.code + 输出 settle 后回读」。但其回读结果只有 `exit_code`/
`completed`：等待超时仍在运行时只报 `result unknown`，与真正失败无法区分；`exit 0` 但
输出为空也会被判为完成；大输出缺少摘要。

## 落点

1. `src/domains/runtime/engine/resource_stack.py`
   - `classify_process_status(exit_code, completed, output_bytes, process_status)`：
     - 已结束且 `exit_code==0` 且输出非空 → `success`；
     - 已结束且 `exit_code!=0` → `failure`；
     - 已结束且 `exit_code==0` 但输出为空 → `unknown`（空输出不得当成成功）；
     - 未结束且快照 status 表示仍在运行 → `running`；其余 → `unknown`。
   - `summarize_output(stdout, stderr, ...)`：仅在输出超过阈值时回传摘要，按
     branch-guard 阻断原因 > 失败错误行 > 成功 refs 行取一条关键行；只扫描尾部
     有限字节，避免超大文件全量读取。
   - `read_process_output(..., process_status="")`：新增 `status` / `summary` /
     `output_bytes` 字段；`completed`/`exit_code` 原语义不变。
   - `TaskResourceStack.read_process_output` 透传 `process_status`。

2. `src/domains/runtime/agents/hwcloud_acp.py`
   - `_call_process_reader` 在回读器签名接受时透传快照 `status`（`process_status`），
     回读侧一次算出 `status`；
   - `_decorate_tool_output`：把 `status` 写入 `tool_finish` 结构化字段；
     未取得终态（running/unknown）时保留 `retry_unsafe` 语义与「勿盲目重试」提示；
     运行中额外带 `process_id`，便于核对；
   - `_format_tail_section`：工具结果追加 `[status: ...]` 与 `[summary]` 段；
   - `process_results` 按 `toolCallId` 原位更新，同一工具调用后到的终态覆盖先前的
     running/unknown 快照，避免 `done` 归档停留在旧状态。

3. `src/domains/runtime/agents/executor.py`
   - `tool_finish` 与 `done.process_results` 的脱敏键补充 `summary`（摘要来自日志，
     可能含敏感串）。

4. 文档
   - `help/usage/cli.md` 增加「长命令后台化与结果判读」小节；
   - 本目录 `spec.md` / `plan.md` / `task.md`，并更新 #5300 判读指引中的状态口径。

## 并发与超时

- 等待仍受 `HWCLOUD_PROCESS_WAIT_SECONDS` 限（默认 120s），不新增无界阻塞；
- 超时后不再盲等，直接以 `running` 返回进程标识与日志路径，调用方可稍后回读；
- 等待预算耗尽仍未拿到 exit.code 时探测快照 PID：进程已死（异常退出、未写 exit.code）
  则降级 `unknown`，只有 PID 仍存活才保留 `running`；运行中文案以 `[status: running]`
  口径说明「仍在运行」，不与 `[result unknown]` 混用；
- 等待期 `process_wait_active` 机制不变（豁免 text 静默截断）。

## 配置

| 配置 | 默认 | 语义 |
|------|------|------|
| `HWCLOUD_PROCESS_WAIT_SECONDS` | 120 | 等待 exit.code 落盘上限，0 关闭等待（沿用 #5300） |
| 摘要阈值 `_SUMMARY_MIN_BYTES` | 64 KiB | 输出达到该大小才生成摘要 |

## 测试

`tests/runtime/test_issue_6260_process_result_status.py`：
- 状态分类：success / failure / unknown（空输出）/ running；
- 等待超时仍在运行 → `status=running` + `retry_unsafe`，结果文案保留「勿盲目重试」；
- `exit 0` 输出为空 → `unknown`，工具结果如实保留 `[exit code: 0]`，但以
  `[status: unknown]` + 「输出为空」明确不判为成功；
- 超大输出摘要优先级：branch-guard 原因 > 失败行 > 成功 refs 行；
- 同一 toolCallId 后到终态覆盖 `process_results` 中的 running 快照。
- 既有 #5054 / #5300 用例保持通过。