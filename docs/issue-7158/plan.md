# Plan: Issue #7158

## 1. wrapper 执行身份自检

`_ndjson_common.py` 新增 `IDENTITY_EVENT = "wrapper_start"` 与 `emit_identity(wrapper_name)`：以自身
`__file__` 与公共模块的 sha256 前 12 位作为内容指纹，在启动引擎前发出。指纹含公共模块，覆盖
`/tmp/_ndjson_common.py` 残留旧版（旧版 `run_once` 无 `stdin_text` 参数）这一形态。

平台侧 `agents/sandbox/wrapper_identity.py`：`expected_identity()` 对「本次写入的 wrapper 与公共模块
正文」算同一口径指纹，`mismatch()` 返回空串或可进 task_errors 的诊断文本（含沙箱侧与代码树侧两组
指纹）。

`agents/executor.py` PTY 分支写入两份文件后算出期望指纹；收到 `wrapper_start` 即比对，一致记 INFO
（把该 provider 实际执行的 wrapper 版本落进任务日志），不一致/未收到在 done 的 `errors` 前置诊断。
自检只在 `pty_use_ndjson_common()` 的 wrapper 家族上启用——`acp_wrapper.py` 自带协议，不做指纹。

## 2. 失败取证：脱敏 argv

- 云链：`_ndjson_common.emit_done()` 增加 `argv`/`prompt` 参数，非零退出时追加
  `<engine> argv: ...`；prompt 元素换成 `<prompt N chars: 首段>`，整体截断 800 字符。
  `opencode_wrapper.py`、`codearts_wrapper.py` 传入自己的 `cmd`。
- 本机链：`executor.py` 新增模块级 `_argv_evidence(cmd, prompt, tokens)`，在非零退出的 `_diag`
  分支里入 errors/diagnostics（走既有 `_report_error_evidence` → task_errors）。

## 3. `-` 开头 prompt 的 argv 归一

新增 `engine/prompt_argv.py`：`positional_prompt_args()`（`--` 结束选项解析）与
`option_value_args()`（`-o=PROMPT` 显式赋值）。hermes 用后者（`chat -q` / `-z` 都是选项值），
codearts 用前者（`run` 的尾随位置参数）；`codearts_wrapper.py` 在沙箱内按同一规则拼 argv
（沙箱内不能 import src 树，规则随公共模块下发）。opencode 仍走 stdin，归一形态是「prompt 不进 argv」。

## 4. 非 PTY 云链丢 prompt

`Capability.INTERACTIVE_STDIN` 已由 `CloudSandboxBase` 声明、`devbox` 声明，`CubeSandboxInstance` 未声明
（`commands.run` 的 `send_stdin` 是空实现）。`_run_cloud_sandbox` 非 PTY 分支在有 `stdin_payload` 而平台
未声明该能力时以 `exit_code=-1` + 明确错误收口，不再静默丢 prompt。

## 5. 测试

- `tests/runtime/test_issue_7158_prompt_argv.py`：同类解析器（argparse 选项值 / yargs 位置参数）
  的假 CLI，证明归一的 argv 被接受、原始 argv 被拒；wrapper 端跑真实 `codearts_wrapper.py`。
- `tests/runtime/test_issue_7158_wrapper_identity.py`：指纹一致/不一致/未上报三态、旧版公共模块
  （无 `stdin_text`）的指纹差异、两进程边界的协议常量一致性、全 wrapper 家族都发身份事件。