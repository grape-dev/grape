# Issue #5300 方案设计：后台化命令输出落盘时序修复

## 背景

hwcloud CLI（openagent-go）的 shell 工具在命令超过等待阈值（默认 30s）后转为后台执行，
立即返回 `[process: <id>] PID ...` 快照与 `── output files ──` 三条落盘路径
（`stdout.log` / `stderr.log` / `exit.code`）。子进程结束前这三份文件仍为空。

Issue #5054 的包装层在收到快照后立即回读，因此长命令（尤其 `git push`）会拿到
空 `exit_code` / `stdout` / `stderr`，无法判定成败；按 runbook 盲目重试时，首次 push
可能已成功，远端 ref 已更新，从而返回误导性的
`remote: error: cannot lock ref ... is at ... but expected ...`。

## 落点

1. `src/domains/runtime/engine/resource_stack.py`
   - `exit_code_ready(path)`：以 `exit.code` 可解析为进程完成哨兵；
   - `wait_for_exit_code(path, timeout, poll_interval)`：阻塞等待完成哨兵，超时降级 False；
   - `wait_for_output_settle(stdout, stderr, ..., exit_code_path)`：`exit.code` 落盘后再等
     输出文件大小连续稳定（settle），覆盖 openagent-go「先写 exit.code、后 flush 输出」的
     写入顺序；`exit.code` 已就绪但输出仍为空时，空文件的稳定不算完成证据，继续轮询到
     出现非空内容或预算耗尽（J4：flush lag > settle 窗口也能读到迟到输出）；
   - `read_process_output(..., wait=False, wait_timeout=0, poll_interval=0.1)`：
     `wait=True` 时先等 `exit.code` 落盘、再等输出 settle 后才回读；等待总预算以
     `wait_timeout` 为上限，settle 复用退出等待后的剩余预算（不会叠加成近 2× 上限）；
     `exit_code` 只读一次并与 `completed` 同源计算（`completed = exit_code is not None`），
     消除两步之间的竞态；
   - `TaskResourceStack.read_process_output` 透传 wait 参数。

2. `src/domains/runtime/agents/hwcloud_acp.py`
   - 新增 `HWCLOUD_PROCESS_WAIT_SECONDS`（默认 120s，任务 env 优先，0 关闭等待）；
   - `_HwcloudACPSimpleClient._decorate_tool_output`：快照一律带 wait 回读（即使 `exit.code`
     已就绪也等输出 settle）；等待期登记 `process_wait_begin/end`；
   - 主循环：reader 线程处于等待期（`process_wait_active`）时刷新 `_last_activity`，
     豁免 `_TEXT_SILENT_TIMEOUT=60` 的 assuming done 截断（H1）；
   - `_is_retry_unsafe_command`：识别 `git push` / `git reset --hard` / `git tag -d` /
     `git branch -D` / `git clean -f*` 等重试有副作用的命令，每轮只计算一次（J3）；
   - `_call_process_reader`：用 `inspect.signature` 逐参检测回读器是否接受
     `wait`/`wait_timeout`/`poll_interval`（J2：只附加签名显式声明的参数，兼容只接受
     `wait` 的旧回读器），不再 `except TypeError` 吞掉回读器内部真实错误；
   - `completed` 统一以回读器返回值 `result["completed"]` 为准，不再用 `exit_code` 重算（J1）；
   - 结果未确认（`completed=False`）时：敏感命令追加「结果未知，核查远端后再决定是否
     重试，勿盲目重试」提示并置 `retry_unsafe=True`；普通命令给出通用结果未知提示。

## 并发与超时

- 等待发生在 ACP reader 线程；快照命令的 stdout/stderr 已重定向到落盘文件，ACP pipe
  不会因该命令写满，等待不会造成 reader 排空背压死锁；
- 主循环以 `process_wait_active` 判定等待期，避免「末事件为 text + 60s 静默」误判任务
  完成并截断（reader 仍在等待）；
- 等待上限默认 120s（`wait_for_exit_code` 与 settle 共用同一份预算，总耗时不超过该上限）；
  超时仍降级为结果未知（保留已可读内容 + `retry_unsafe` 提示）。

## 兼容与降级

- 非快照普通输出不变；`--no-wrap` / `HWCLOUD_SESSION_NO_WRAP` 全局透传不变；
- 快照每次都做一次输出 settle（默认 0.3s 稳定窗口），覆盖 `exit.code` 先落盘场景；
  输出为空且 `exit.code` 已就绪时持续等待到出现内容或预算耗尽，避免 lag 假象；
- 等待超时不抛异常，仅标记 `completed=False`，并保留已可读的尾部内容与日志路径；
- 旧回读器不支持 wait 参数时由 `inspect.signature` 判定后回退为无等待调用。

## 配置

| 配置 | 默认 | 语义 |
|------|------|------|
| `HWCLOUD_PROCESS_WAIT_SECONDS` | 120 | 等待 `exit.code` 落盘的上限秒数，0 关闭等待 |
| `HWCLOUD_OUTPUT_TAIL_LINES` | 20 | 尾部回显行数（沿用 #5054） |
| `HWCLOUD_SESSION_NO_WRAP` | 关 | 全局原样透传（沿用 #5054） |

## 测试

`tests/runtime/test_issue_5300_process_output_timing.py`：
- 复现进程结束前空文件不可判读；
- `wait_for_exit_code` / `read_process_output(wait=True)` 等待后拿到非空结果；
- 「exit.code 先落盘、输出后 flush」顺序经 settle 后仍读到非空输出（含 flush lag
  0.6s > settle 0.3s 的确定性用例，以及空输出稳定不被误判完成）；
- `completed` 与 `exit_code` 同源、以回读器 `completed` 为准；
- 装饰层对 running 快照等待并回填 exit_code/stdout/stderr；
- 等待期 `process_wait_active` 置位并复位，主循环豁免 text 静默截断（源码顺序断言）；
- `inspect.signature` 逐参检测 wait 参数（只接受 `wait` 的旧回读器不被附加额外参数）；
  回读器内部 TypeError 不被吞掉；
- `git push` 等待超时明确提示勿盲目重试并标记 `retry_unsafe`；
- 非敏感命令通用提示与旧回读器兼容回退。