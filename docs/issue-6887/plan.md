# Issue #6887 方案设计（plan）

## 1. `src/domains/runtime/engine/os_adapter.py`

新增 `/proc` 归属原语（Linux；Windows 返回空集合，不改变 `taskkill` 语义）：

| 原语 | 作用 |
|------|------|
| `_proc_stat_tail(pid)` | 切分 `/proc/<pid>/stat`：comm 可含空格与括号，只能从右括号后起算 |
| `proc_ppid` / `proc_pgid` / `_proc_start_ticks` | 父进程 / 进程组 / 启动节拍（pid 复用护栏） |
| `proc_alive(pid)` | 存活判定；僵尸态（`Z` / `X`）视为已退出——再发信号无效 |
| `proc_cmdline(pid)` | 命令行，`\0` 归一为空格 |
| `_proc_snapshot()` | 一次扫 `/proc`，每进程 `{pid, state, ppid, pgid, cwd, cmdline, age, start}`（存活秒数由 `start` 节拍对 `/proc/uptime` 算出） |
| `ancestor_pids(pid)` | 祖先链，宿主服务自身进程树靠它剔除 |
| `dir_within(path, root)` | 归属前缀判据唯一实现：先剥 cwd 的 `" (deleted)"` 后缀再比真实路径 |
| `task_workspace_processes(workspace, exclude)` | cwd 落在工作区内的存活进程快照（唯一归属口径） |
| `cmdline_has_task_marker(cmdline)` | 执行器 / 测试标记，按 token 边界正则匹配 |
| `escaped_process_pids(pid, workspace)` | `killpg` 盲区：目标的子孙中不在同组者，以及父链已断但 cwd 归属 + 命令行带标记者 |
| `_signal_targets(targets, sig, ...)` | 发一轮信号，返回（送达集合, 失败列表）；组长走 `killpg`，否则逐个 `os.kill` |
| `terminate_process_tree(pid, force, grace_seconds, workspace)` | 两级清理，返回 `killed` / `escaped` / `failed` / `escalated` |

`kill_process_tree(pid, force, grace_seconds=None)` 保持布尔返回，作为单发信号入口复用
`terminate_process_tree`；`grace_seconds` 给定时即为两级清理，既有调用点（`takeover`、
`agent._kill_stale_engine`）节奏不变。

`killed` 只收信号送达的 pid：`os.kill` / `os.killpg` 失败的 pid 进 `failed` 并记 warning，
避免把「已尝试」当「已终止」污染回收计数。升级 SIGKILL 前用快照 `start` 复核同一 pid 仍是
同一进程（pid 复用护栏）。

数值 env 走 `_env_float` 容错解析：非法值回落默认并 warning（本模块被运行引擎广泛导入）。
`TERM_GRACE_SECONDS` 读 `PROCESS_TERM_GRACE_SECONDS`（暂定 5s，无测量来源，env 覆盖保留），
executor 收尾缺省与巡检升级共用该值。

## 2. `src/domains/runtime/agents/executor.py`

- `_terminate_proc(proc, label="", grace_seconds=None)`：POSIX 分支改为
  `terminate_process_tree(proc.pid, grace_seconds=..., workspace=getattr(proc, "_grape_cwd", ""))`，
  随后 `proc.wait()` 确认回收，日志记录 `killed` / `escaped` / `failed` / `escalated`，并返回
  事实字典。`grace_seconds` 缺省取 `os_adapter.TERM_GRACE_SECONDS`；取消路径与流作用域收尾
  显式传 3s（更窄，代码注释注明理由）。Windows 分支保留 `taskkill /T /F` 与「杀不掉且仍
  存活 → RuntimeError」的现语义。
- `terminate_task_agents`：汇总本轮所有进程的事实（`killed` / `escaped` / `failed` /
  `escalated`）并返回；`_close_exec_scope` 经 `_terminate_proc` 同样走两级清理。

## 3. `src/domains/runtime/engine/cleanup.py`

- `_sweep_orphan_processes_once(workspace=None)`：按
  `task_workspace_processes(config.WORKSPACE_DIR, exclude=祖先链)` 取候选，逐个过闸门
  （父进程存活 / 存活时长阈值 / 命令行标记 / 活跃任务 cwd），通过者两级清理。
  返回 `removed` / `kept` / `escalated` / `failed` / `deferred` / `kept_by_reason` / `probe_failed`；
  进程回收不并入目录口径的 `cleaned`。数据库读走免锁通道 `bulk_read.reader()`；探测失败当轮
  全部保留（fail-closed）。
- 活跃态集合派生 `src/kernel/task_states.ACTIVE_TASK_STATUSES`（含 `pending_self_report`），
  两处查询（`_query_active_task_ids` / `_query_active_task_cwds`）共用同一占位符来源。
- 挂载位：`sweep_loop` 在副本锁释放之后调一次（`sweep_once` 不再调用它）——逐候选等一个
  宽限期，持锁跑会把副本互斥锁的持有期拉成候选数的倍数。
- 新增 env：`SWEEPER_PROC_ORPHAN_MODE`（`on` / `dry` / `off`，取值非法按 `dry`）、
  `SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS`（暂定 300）、`SWEEPER_PROC_ORPHAN_MAX_PER_ROUND`（默认 20）。
- 指标通路：`proc_orphan_metrics_snapshot()` 返回最近一轮四项计数（dry 的本应回收数计入
  `removed`）。

## 4. 指标通路（架构守护 A13）

按 #4445 / #5370 同型四段，缺任一段该特性在真实拓扑里都是监控盲区：

| 段 | 文件 |
|----|------|
| worker 快照 | `cleanup.proc_orphan_metrics_snapshot()` |
| 心跳载荷 | `state_db_maintenance.worker_metrics_snapshot()` 并入 → `routes/runtime.py` `HeartbeatBody` 四字段（缺省 `None`）+ 动态 SET「携带才写」 |
| 落库 | `src/domains/runtime/migrations/proc_orphan_metrics_columns.py`（`202612160006`，注册式 safe + post_check） |
| 采样 | `runtime/public` `runtime_credentials_proc_orphan_rows` → `insight/observability/proc_orphan.py`（`grape_proc_orphan_*` 本机 + `grape_node_proc_orphan_*{host}`），`observability.__init__` 注册 install / collect |

## 5. 测试

| 用例 | 覆盖路径 |
|------|----------|
| `test_setsid_grandchild_reclaimed_on_terminate` | 孙进程自行 `setsid` 脱离进程组，`terminate_process_tree` 仍按 cwd 归属回收 |
| `test_sigterm_timeout_escalates_to_sigkill` | 忽略 SIGTERM 的进程宽限到点被 SIGKILL，事实 `escalated=true` |
| `test_orphan_sweep_reports_removed_and_kept` | 巡检回收工作区内的遗弃进程，保留父进程存活者，计数进快照 |
| `test_deleted_workspace_dir_still_owns_process` | 目录删除后 cwd 带 `(deleted)` 后缀仍判归属（本 Issue 主场景） |
| `test_exited_pid_is_not_counted_as_reclaimed` | 已退出 pid 只进 `failed`，不进 `killed` |
| `test_task_marker_matches_token_boundaries` | 标记按 token 边界匹配，短词不误命中 |
| `test_invalid_numeric_env_falls_back_instead_of_breaking_import` | 非法 env 回落默认，导入不抛 |
| `test_terminate_proc_uses_shared_grace` | 收尾宽限取自 `PROCESS_TERM_GRACE_SECONDS`（配置对收尾生效） |
| `test_active_task_status_set_is_derived_from_kernel_vocabulary` | 活跃态集合派生 kernel 词表 |
| `tests/api/test_issue_6887_proc_orphan_heartbeat.py` | 心跳「携带才写 / None 不覆盖」两态 |
| `tests/insight/test_issue_6887_proc_orphan_metrics.py` | 按 host 采样、脏行容错、`/metrics` 出系列 |

三套都登记在 `.github/workflows/lint.yml`（显式清单制，不登记则改了不跑）。

## 风险

- cwd 反查的误杀面：父链已断的进程必须命令行带标记才回收，人工进程被留在 `kept`；标记按
  token 边界匹配已收紧短词误命中。巡检可用 `SWEEPER_PROC_ORPHAN_MODE=dry` 先观察一轮再转 `on`。
- SIGKILL 打断收尾落盘：宽限期可配；默认 5s 为暂定值，需按收尾路径 SIGTERM→退出的 P95 实测回填。
