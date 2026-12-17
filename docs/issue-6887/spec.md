# Issue #6887 Spec：进程组 + cwd 反查两级清理，收尾与巡检共用判据

## 目标

任务收尾（完成 / 取消 / 超时 / 停机）后，任务工作区内不再残留 agent 起的 node/server 进程；
周期巡检兜底回收已被遗弃的同类进程，并输出可观测、可跨节点聚合的回收计数。

## 现状（改动基线）

- `os_adapter.kill_process_tree(pid, force)` Linux 侧只对目标进程组 `killpg` 发一次信号，
  且不带宽限升级。
- `executor._terminate_proc` 自身实现 SIGTERM → 等宽限 → SIGKILL，但覆盖范围仅限
  `killpg` 能触达的进程组。子进程一旦自行 `setsid`，就脱离该进程组，收尾漏杀。
- `cleanup.sweep_loop` 只扫目录 / 文件级残留，不处理进程级残留：任务被打断后
  `node`/`npm` 子进程继续占 CPU 与端口，工作区目录删了进程还在跑。

## 判据（两处共用，不得分叉）

进程归属任务工作区的唯一判据：`/proc/<pid>/cwd` 落在任务工作区目录内，实现只有
`os_adapter.dir_within` 一处。目录被删后 `/proc/<pid>/cwd` 返回 `"<path> (deleted)"`，
判据先剥后缀再比真实路径——「目录清了进程还在」正是本 Issue 的主场景，不剥后缀就漏。

`killpg` 覆盖不到的逃逸进程只能靠这条判据反查回来。回收动作分两级：
SIGTERM → 宽限（`PROCESS_TERM_GRACE_SECONDS`，暂定默认 5s）→ 仍在则 SIGKILL 并置
`escalated`。宽限期内目标退出、pid 被无关进程复用时，不按旧 pid 发 SIGKILL（快照中的
`starttime` 复核）。

父链已断（父进程先退出、被 reparent 到 init）的进程，cwd 相同只能证明「在该目录里跑过」，
还要求命令行带执行器 / 测试标记才算任务残留——同一目录下人工开的 shell 不属于任务。
标记按 token 边界匹配（`node` 命中 `/usr/bin/node`、`node server.js`，不命中
`node_modules` / `anode`），短词不再靠裸子串命中无关进程。

数值型 env（`PROCESS_TERM_GRACE_SECONDS`、`SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS`、
`SWEEPER_PROC_ORPHAN_MAX_PER_ROUND`）在导入期容错解析：非法值回落默认并告警——`os_adapter`
被运行引擎广泛导入，一个拼错的 env 不得让模块导入失败。

## 期望

1. `os_adapter`：新增 `/proc` 归属原语（进程快照 / 逃逸反查 / 存活 / 存活时长 / 归属判定），
   `kill_process_tree` 的单发语义覆盖逃逸进程，`terminate_process_tree` 提供两级清理并返回
   `killed` / `escaped` / `failed` / `escalated` 事实。`killed` 只含信号确实送达的 pid，
   发送失败单列 `failed`——以「已发信号」计回收会高估。
2. `executor`：`_terminate_proc` 与 `terminate_task_agents` 统一走两级清理，记录
   `killed` / `escaped` / `failed` / `escalated`；宽限缺省取 `os_adapter.TERM_GRACE_SECONDS`
   （取消 / 流作用域收尾显式保留 3s）。Windows 分支保持 `taskkill /T /F` 语义与失败抛错行为。
3. `cleanup`：新增进程级 orphan 巡检，在 `sweep_loop` 释放副本锁之后单独调（逐候选要等
   宽限期，持锁跑会把副本互斥锁的持有期拉成候选数的倍数），共用 cwd 判据与宽限期；单轮计数
   为 `removed` / `kept` / `escalated` / `failed` / `deferred`，不并入目录口径的 `cleaned`。
4. 巡检计数走指标通路：`proc_orphan_metrics_snapshot()` 保留最近一轮值，随 worker 心跳落
   `runtime_credentials`（迁移 202612160006），控制面 scrape 时按 host 转
   `grape_node_proc_orphan_*{host}` 序列（同 #4445 / #5370）；`deploy/alerts.yml`
   对 `failed_total` / `escalated_total` / `removed_total` 设阈值规则（策略性初值）。

## 回收闸门（巡检比收尾更保守）

- 父进程仍存活 → `kept(parent_alive)`（正常在跑的任务）。
- 进程存活时长低于 `SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS`（暂定默认 300s）→ `kept(young)`
  （刚被 reparent，收尾可能仍在进行）。
- 命令行不属执行器 / 测试 → `kept(no_task_marker)`（人在工作区里的进程）。
- cwd 落在活跃任务范围内 → `kept(active_task)`；活跃态集合派生自 kernel 的
  `ACTIVE_TASK_STATUSES`（含 `pending_self_report`：远端任务进程在 worker 上活着等自报，
  漏掉该态会把在跑的任务当孤儿回收）。
- 宿主服务自身进程树、非任务工作区（如 `/tmp`、`/usr`）→ 不在候选集内。
- 逃逸进程反查的范围只取候选自身 cwd，不取节点 `WORKSPACE_DIR`：否则一次回收会把
  同节点其它任务工作区里父链已断的进程一并打进终止集合，包括仍在活跃的任务。
- 单轮回收上限 `SWEEPER_PROC_ORPHAN_MAX_PER_ROUND`（默认 20）之外 → `deferred`，下一轮继续。
- 活跃任务探测失败 → 当轮不回收（fail-closed，`probe_failed=true`）。
- 巡检模式 `SWEEPER_PROC_ORPHAN_MODE`（`on` / `dry` / `off`）：`dry` 只统计不杀，用于先观察；
  dry 的本应回收数同样计入 `removed`，观察期才有信号。

## 默认值来源

`PROCESS_TERM_GRACE_SECONDS=5` 与 `SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS=300` 均为暂定值，
无来源（仓库内相邻取值 3s / 10s 同样无测量），保留 env 覆盖：
`<undecided: 任务收尾路径 SIGTERM→进程退出的 P95 / 收尾取消路径的 P99 实测>`。

同族待决策数值（本 PR 引入的 6 个，原地已标注 `<undecided>`，此处统一登记便于灰度后回收）：

| 数值 | 位置 | 待决策依据 |
|---|---|---|
| `_PROC_ORPHAN_MAX_PER_ROUND=20` | cleanup.py | <undecided: 单轮候选数分布 P95 + 单轮巡检时长预算实测> |
| `MAX_DECLARED_VARS=64` | task_env_declaration.py | <undecided: 仓库声明 env 键数分布 P95 实测> |
| `MAX_DECLARED_VALUE_CHARS=4096` | task_env_declaration.py | <undecided: 单值长度分布 P95 实测> |
| `MAX_WEB_SERVER_TIMEOUT_MS=900_000` | task_env_declaration.py | <undecided: 已知仓构建耗时的上四分位实测> |
| alerts.yml escalated 阈值 `>5` | deploy/alerts.yml | <undecided: 灰度期 escalated/轮分布 P95> |
| alerts.yml removed 阈值 `>=20` | deploy/alerts.yml | <undecided: 灰度期 removed/轮分布 P95>（与 `_PROC_ORPHAN_MAX_PER_ROUND` 同源校准） |

## 验收

1. 收尾 / 取消 / 超时后工作区无残留 node/server 进程（`pgrep`、`ps` 复核）。
2. 自行 `setsid` 的独立 session 孙进程在收尾中被回收。
3. 忽略 SIGTERM 的进程在宽限到点后 SIGKILL 收敛，事实里 `escalated=true`。
4. 目录已删的进程仍按 cwd 判据归属（`(deleted)` 后缀剥离）。
5. 巡检单轮日志含 `removed` / `kept` / `escalated` / `failed` / `deferred`；心跳载荷出现
   `proc_orphan_*`，`/metrics` 出 `grape_node_proc_orphan_*` 序列。
6. 既有进程终止相关测试通过。
