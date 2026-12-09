# Issue #5281 待决策数值（pending-values）

落地来源：MR !3432 架构守护 B2 数值门禁（一手错误帧上报体量上限）。登记规则同
docs/issue-5490/pending-values.md。

当前两个值可由环境变量覆盖（`_env_int` 回落默认），改值不改代码：

## 待决策数值

- `MAX_TASK_ERROR_FRAMES = 5`（`src/domains/runtime/engine/client.py`，单条上报携带
  的手错误帧条数上限，env `GRAPE_TASK_ERROR_FRAMES`）：
  <undecided: 需要 worker 侧单任务 error 帧条数分布（p95）实测。上限之外的帧会以
  丢弃计数留痕（F5），但「保留几条足够归因」需要真实分布定案>。当前 5 为临时占位。
- `MAX_TASK_ERROR_CHARS = 300`（同文件，单帧字符上限，env
  `GRAPE_TASK_ERROR_CHARS`）：
  <undecided: 需要错误帧长度分布（p95）实测；超限截断已带 `…[truncated]` 标记，
  但 300 是否足以保留 ProviderError / context-window 这类根因文案需实测确认>。
  当前 300 为临时占位。

## 定案口径

两值都属「协议侧上报体量」，不是服务端存储上限：调大只影响单个完成请求的体积与
事件详情可读性，不影响落库结构。定案时以真实分布落默认值，并同步本文件与代码注释。