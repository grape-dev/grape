# Issue #5371 Spec：Windows worker 注册后 hermes ACP 探活永久阻塞与心跳自愈

## 背景

Windows worker 注册成功后的「首轮引擎探测」在 hermes 引擎上永久阻塞（4/4 复现），
日志停在 `worker engine probe: testing hermes...`，进程存活但 `_run_loop` 从未执行、
在线态心跳从未创建 → 服务端 `last_seen` 不再刷新，设备被判离线（实测 >16h）。

代码级根因：
1. `agent.py` 注册路径 `await asyncio.to_thread(_probe_after_registration, installed)`
   是**同步等待探测线程返回**；探测线程一旦不返回，主协程永久挂住。
2. ACP 探测内部存在多处无 deadline 的裸 I/O：`_send()` 的 `stdin.write/flush`、
   失败分支与 `_acp_stderr_tail()` 的无参 `proc.stderr.read()`（读到 EOF 才返回）。
   `RUNTIME_ACP_PROBE_TIMEOUT` 只约束 `_read_response`，管不到这些点。
3. Windows 上 `hermes.exe` 是 shim，会再拉起 `python.exe -I ... acp` 孙进程；
   `proc.terminate()` 只终止直接子进程，孙进程仍持有管道写句柄 → EOF 永不出现 →
   `_close_proc_pipes()` 的唤醒条件永不成立；阻塞发生在 `return` 表达式求值阶段，
   `finally` 的 terminate/wait/kill 执行不到，子进程树不回收，形成自持死锁。
4. `start-worker.ps1` 的 daemon 只按「python 进程是否退出」判活，进程存活但主协程
   挂住时不重启、不写日志 → 故障无法自愈。

## 目标

- 任一引擎探测（含 hermes ACP）必须在**有限时间内**返回 `ok`/`fail`；
- 无论探测结果如何，`_run_loop` 必然执行、`_presence_heartbeat_loop` 必然创建、
  `last_seen` 正常刷新；
- 探测结束/超时后探测子进程树（含 Windows 孙进程）被完整回收，无残留管道句柄；
- 主循环停滞时 daemon 能检测「心跳/日志停滞」并重启 worker（自愈）。

## 范围

In scope：
- `src/domains/runtime/engine/agent.py`：注册后探测总预算调度、ACP 探测 I/O deadline、
  Windows 进程树级回收、在线态心跳落盘信号；
- `src/domains/runtime/engine/probe_dispatch.py`：探测预算语义单源（`probe_total_budget`）
  与 deadline 向下传递；
- `scripts/start-worker.ps1`：心跳/日志停滞看门狗；
- `tests/runtime/test_issue_5371_probe_budget.py`：总预算、裸 stderr.read 超时、
  进程树（孙进程）回收、daemon 看门狗源码断言。

Out of scope：hermes 引擎自身缺陷修复、服务端在线判定策略调整、非 Windows 平台的
额外优化（仅在无额外复杂度前提下顺带兼容）。

## 验收标准

- [ ] Windows + PATH 命中 hermes：全量探测完成，不再停在 `testing hermes...`；
- [ ] 有限时间内进入 `_run_loop` 并创建在线态心跳，`last_seen` 正常刷新；
- [ ] 探测结束/超时后 `hermes.exe acp` 及其 `python.exe` 孙进程被回收；
- [ ] 主循环停滞时 daemon 在设定窗口内检测并重启 worker；
- [ ] 新增测试覆盖三类场景，现有测试通过。