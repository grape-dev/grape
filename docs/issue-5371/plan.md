# Issue #5371 方案设计

## 1. 探测总预算（注册路径有界收口）

- `probe_dispatch.probe_total_budget()` 为总预算单源：`RUNTIME_PROBE_TOTAL_BUDGET`
  （默认 300s，合法区间 30~3600s，非法值 WARNING 后回落默认）。
  - **300s 的来源（架构守护 B2 复审勘正）：best-effort 上界，不覆盖最坏情况。**
    串行最坏需求按真实单步量算为 4 个 acp_handshake 引擎（hermes / hwcloud /
    aishell-dsh / codearts-acp）× 单次尝试上限 90s（`_acp_default_deadline` =
    probe_timeout×2 + prompt_timeout = 30+30+30）+ 7 个 cli_run 引擎 × 30s
    = 570s ≫ 300s；冷启动重试是再跑一次完整尝试（再至多 90s）而非 30s。
    300s 取值依据（五源口径）：
    - Proposed value：300s（策略值，Business requirement——启动窗口上界）；
    - Source：启动期判活心跳由 `_startup_liveness` 覆盖（15s 心跳 × 12 = 看门狗
      180s 窗口），探测须在此之前收口且远小于 worker 周期补探 600s；
    - Risk lower（<90s）：首个 ACP 引擎单次尝试即超窗，健康引擎首轮恒 fail；
    - Risk higher（≥600s）：注册后主协程空等最长一整个补探周期，启动变慢；
    - Confidence：provisional——<undecided: 需多引擎冷启动实测 p95 收紧>；
    - env 出口：`RUNTIME_PROBE_TOTAL_BUDGET`（30~3600s 边界为护栏防呆，无实测依据）。
    语义保证：预算耗尽的引擎按 `fail` 记账（暂时性结论）并继续下一引擎，
    `_worker_probe_loop`（默认 600s 周期）下一轮补探纠正——非永久离线判定。
- `agent._run_registration_probe(installed)`：
  - 计算 `deadline = monotonic + budget`；
  - `asyncio.create_task(asyncio.to_thread(_probe_after_registration, installed, deadline))`；
  - `await asyncio.wait({task}, timeout=budget + RUNTIME_PROBE_BUDGET_GRACE)`
    （`RUNTIME_PROBE_BUDGET_GRACE` 默认 **10s**，来源：线程不可取消，预算耗尽后主协程
    最多再等「卡在单个阻塞步」的那一步收口——进程树终止的既有上界：Windows
    `taskkill /T /F` 的 `timeout=10`，POSIX `_terminate_proc_tree(grace=5.0)`
    的进程级等待 + 管道 drain 采样，取两者较大值 10s）；
  - 超时：把「本轮尚未产生观测」的引擎按 `fail` 记账（`_mark_unprobed_engines_failed`，
    依据 `last_probe` **解析成时间戳**后比较——不按键序比 ISO 串，微秒为 0 时字典序与
    时间序相反），然后继续主循环。
- 不用 `wait_for(shield(task))`：`wait_for` 超时会等待被 shield 的线程任务真正结束，
  等于又把主协程挂回去（本 Issue 病根）。`asyncio.wait` 只返回、不取消。

## 2. ACP 探测 I/O deadline

- `_probe_step_timeout(default, deadline) = min(default, remaining)`；预算耗尽返回 0。
- `_send_bounded(proc, payload, timeout)`：stdin 写入放守护线程，`join(timeout)` 超时
  抛 `_ProbeIOTimeout`（writer 线程显式遗弃留痕，由树级终止收口——CS7-07）；
  调用方终止整棵进程树。acp_handshake 引擎面现含 hermes / hwcloud / aishell-dsh /
  codearts-acp 四个（B2 勘正：与 descriptor 清单对齐，旧文「三个」漏 codearts-acp）。
- `_acp_stderr_tail(proc, timeout=1.0)`：
  - Windows：直接读 `_win_acp_stderr` drain 缓冲区快照（绝不碰管道）；
  - POSIX：`select + os.read` 有界收集 ≤16KB。
  替换原 `proc.stderr.read()`（EOF 依赖，孙进程持写句柄时永不返回）。
- `_probe_hermes_acp_once(cli_path, deadline=None)`：`_acp_probe_deadline()` 取
  「外部总预算」与「单次 ACP 上限（2×step + prompt）」的较小值；各步骤 timeout 由
  `_probe_step_timeout` 计算；冷启动重试仅在预算有剩余时进行。

## 3. Windows 进程树级回收

`_terminate_proc_tree(proc, grace=5.0)`：
- Windows：`taskkill /PID <pid> /T /F`（树级），随后 `wait(grace)`，未退出再强杀；
- POSIX：`os.killpg(os.getpgid(pid), SIGTERM)`（Popen 均 `start_new_session=True`），
  超时后 SIGKILL；异常回退到单进程 terminate/kill。
用于 hermes/hwcloud/aishell 的 finally 与失败分支，保证 EOF/回收可达、`finally` 必执行。
aishell 的 `proc.stdin.close()`（管道满时会阻塞）改为先树级终止再关管道。

## 4. daemon 停滞看门狗（start-worker.ps1）

- worker 侧：`_presence_heartbeat_loop` 每轮调用 `_touch_liveness_heartbeat()` 刷新
  `data/logs/worker-heartbeat` 的 mtime（路径为固定安装目录派生，不设 env 覆盖；测试用
  monkeypatch `_liveness_heartbeat_path` 隔离），与心跳
  HTTP 结果无关（只看循环是否还在转）。
- **启动期同口径（复审 C-1 / F1r）**：`_presence_heartbeat_loop` 只在 `_run_loop` 里创建，
  而它之前的整段启动路径都可能长时间无日志、无信号——注册 + 首轮探测最长
  `probe_total_budget() + _PROBE_BUDGET_GRACE` = **310s**，其后的启动巡检
  `_patrol_workspaces_startup()` 里单个 git 调用上界就是 **900s**（`repogit.py` 的默认超时）。
  覆盖方式：调用点用 `async with _startup_liveness():` 同时包住「注册探测 + 启动巡检」，
  `_startup_liveness()` 进入时同步刷一次心跳，并起 `_startup_heartbeat_ticker`
  每 `RUNTIME_HEARTBEAT_INTERVAL`（默认 15s，与在线态心跳读同一个 env，单源）续刷，块退出（即
  `_run_loop` 即将创建在线态心跳）时才 cancel——判活信号在整段启动窗口内不断档。
- daemon 侧：`WaitForExit()` 改为 `HasExited` 轮询（5s，= 窗口/36，窗口内至少 36 次采样）+ 看门狗：
  - 信号文件优先 `worker-heartbeat`，缺失则回退 `devops-bot.log` mtime；
  - **基线 = `max(信号 mtime, 本次启动时刻)`**（复审 C-1）：上一轮崩溃残留的心跳文件可能
    比本次启动还「新」，不与 `$LaunchUtc` 比对会把 idle 算成超窗、直接杀掉刚启动的健康 worker；
  - `GRAPE_WORKER_STALL_TIMEOUT`（默认 180s = 12× 默认心跳 15s，0=关闭）；启动后先给一个窗口的宽限；
  - 超窗即 `taskkill /PID <pid> /T /F` 终止 worker 进程树，落 `STALL` 日志，随后走
    既有重启计数（10 次/小时上限、5s 退避）。
- **180s 的取值依据（复审 待决策 1）**：窗口不需要覆盖 310s 的探测预算——启动期由 worker
  侧 ticker 每 15s 续刷心跳（上一条），daemon 只需比心跳间隔和一次冷启动重试的静默粒度更大；
  取 12× 心跳间隔（180s）既容纳 `HasExited` 轮询与 `Start-Sleep 5` 抖动，又能在主循环真挂住时
  在一个窗口内止损。若把该值调到 ≥310s，等同于放弃对「主循环挂住」的止损灵敏度。

## 5. 风险与缓解

| 风险 | 缓解 |
|------|------|
| 总预算过短误判慢引擎为 fail | 默认 300s 为「各引擎单步超时相加」的策略上界（推导见 §1，非实测值）；可配；fail 只影响首轮 probe_results，首探窗口/周期探测继续纠正 |
| 树级终止误伤无关进程 | 仅对探测自己 Popen 的进程（pid 记录的树）执行 |
| daemon 重启风暴 | 复用既有重启计数与退避；停滞判定窗口 180s 远大于心跳 15s |
| Windows 无 `taskkill` | 异常回退到 `proc.terminate()/kill()`，不阻断探测失败返回 |