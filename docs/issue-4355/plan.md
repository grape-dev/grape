# Issue #4355 方案：归因、分页形态取舍与批量证据改造

## 1. 归因（先测量，再改）

在巡检 leader `ecs-grape-master-004` 上以真实代码 + 真实运行库测量单轮
`detect_broken_chains`（7 天窗）的分查询成本：

| 环节 | 次数 | 单次 | 合计 |
|---|---|---|---|
| 候选分页（keyset，18 页） | 18 | 3–5ms | **126ms** |
| `issue_terminal` | 4,167 | 4.5ms | **18.9s** |
| `l2_downstream_exists` | 233 | 85ms | **19.2s** |
| `structured_handoff_exists` | 1,662 | 1.7ms（两次查询） | 2.8s |
| 场景推导 `derive_next_target_from_scene` | 322 | 9.6ms | 3.1s |

结论：**慢扫描的主体不是分页 SQL**（分页 126ms 可忽略），而是判定循环里的
**逐候选单行查询 N+1**；轮成本 = O(窗内完成任务数) × 单次往返，所以任务量越大每轮
固定耗时越久。`l2_downstream_exists` 的 SQL 无可用索引（`EXPLAIN` → `type=ALL`，
13 万行全表），是单次成本最高的一路。

## 2. 分页形态（AC③）：按 Spec 采用，并记录实测代价

Spec 建议把分页改成 `completed_at > ? OR (completed_at = ? AND id > ?)` +
`ORDER BY completed_at, id`，固定走 `idx_tasks_status_completed_id(status, completed_at, id)`，
MySQL 方言再注入 `FORCE INDEX` 兜底。本 PR 按此实现。

生产库实测（MySQL 8.4，124,440 行 / 7 天窗 27,828 行）：

| 形态 | EXPLAIN | 单页 500 行 |
|---|---|---|
| 原 `id > ? ORDER BY id` | `type=range`，`key=PRIMARY` | **2.9ms** |
| 本 PR 复合游标 + `FORCE INDEX` | `type=range`，`key=idx_tasks_status_completed_id`，**Using filesort** | **107.5ms** |

原因：`completed_at` / `status` 是 TEXT 前缀索引（`sub_part=191`），MySQL 无法用前缀
索引满足 `ORDER BY completed_at, id`，计划退化为整窗排序。

**这是一个显式取舍**：AC③ 要求「不再 PRIMARY 区间扫描」，而本查询的 PRIMARY 区间扫描
恰是最省的形态（按主键序取满 500 行即停）。采用 Spec 形态的代价是每轮多付约 6s
（56 页 × 107.5ms vs 0.16s）。两种形态的单页实测数字已写入
`_iter_completed_tasks` docstring 与本文件，并由用例钉住，便于后续按数据决定是否回退
（回退只需改回 id 键集，不动索引）。

## 3. 真正的修复：轮内批量证据（`_ScanEvidence`）

判定循环里每个谓词只依赖一组稳定的键（issue 号 / (repo, issue) / task_id），同一批键
在轮内被反复查。因此在判定前**一次性批量拉回**，判定循环语义与调用入口完全不变，命中
缓存即零查询，任一段预取失败则该段自动回退单行查询（fail-open）：

| 预取段 | 批量读口 | 替代的逐候选查询 |
|---|---|---|
| issue 终态 | `issue_statuses_by_numbers`（分块 IN） | `issue_status_by_repo_number` |
| issue 卡片关键列（stage / 子任务归属） | `issue_card_batch`（分块 IN） | `get_issue_stage` / `issue_stage_by_repo_number` |
| a2a 事件证据 | `a2a_events_by_issues`（分块 IN） | `event_a2a_created_agent` / `event_payload_status_a2a` / `event_created_ats_by_types` |
| 源任务 `event_seq` | `task_event_seqs`（分块 IN） | `task_event_seq` |
| L2 下游任务 | `tasks_created_at_by_repos`（**整轮一次**，跨仓单次全表扫） | `task_created_at_by_agent`（每仓一次全表扫） |

L2 的 SQL 阈值取「本轮最早 `completed_at`」的 ISO / 空格双格式并集作为安全超集，
精确比较仍在 Python 侧按解析后的时间逐条完成——与单行查询判定等价。

**失败回退的粒度是「键」而不是「段」**（PR #2232 复审 Required 修正）：读口按块分片，
块级异常可能只毁掉其中一片。`a2a_events_by_issues` 因此返回 `BatchRows`（`dict` 子类，
`completed_keys` 只收**成功块**覆盖的键）；`_build_evidence` 只把确认取到结果的键写进
`event_keys`。未确认的键留在 `_MISS` 侧，`a2a_rows()` 返回 `_MISS`，
`structured_handoff_exists` / `l1_event_exists` / `has_newer_issue_event` 三条判定各自
回退单行查询——与其余 4 段同口径。反例（已修）：把「调用没抛异常」当成「所有键都已
查过」，块内失败会被记成「确实无证据」，误报随 `insert_findings_batch` 落库进 known
集且不自愈。

缓存只活一轮：`detect_broken_chains` 的 `finally` 清空，异常路径同样清空（有用例）。

## 4. 计时插桩（AC②）

两级粒度，随 `scan done` 日志单行输出：

- 轮级 `phases=[...]`：探针各路（`completed_cutoff` / `running` / `queued` /
  `unclaimed` / `failed_dispatch`）+ `known_set` / `broken_chain` / `zombie` /
  `dispatch_stalled` / `insert` / `purge`；
- 断链内部 `timings`：`broken.prefilter` / `broken.prefetch` / `broken.terminal` /
  `broken.texts` / `broken.judge` + `broken.candidates`（候选数）。

短路轮同样输出 `phases=[...]`（探针耗时）；慢扫描告警行后追加 phases 行，Loki 的
`slow scan` 查询口径不变。

## 5. 结果（真实拓扑，同一代码同一库）

| 口径 | 修复前 | 修复后 |
|---|---|---|
| 单轮 `detect_broken_chains`（4,147 候选） | 47.3s | **3.8s** |
| 同 600 个真实候选的判定循环（等价性校验） | 20.3s | **1.0s** |
| 同 18,344 个候选的整轮 | 76.6s | **7.1s** |
| 判定结果差异（同快照逐字段比对） | — | **0** |

## 6. 风险与边界

- 批量读口失败 → **按块/按键**回退单行查询（非静默漏判），告警留痕；
- 合法 issue 号是字符串（gitee ident）：批量键统一 `_native_issue_number` 归一化后
  `str()` 作索引键，与单行查询同一口径；
- 零候选轮不进入预取（探针短路仍为 5 条常量级 `LIMIT 1`），空窗轮成本不变；
- 分页形态的 6s/轮代价见 §2，属 AC③ 取舍，待 reviewer 决定是否回退。

## 7. completed 探针去掉 ORDER BY（复审 Optional ④，已采纳）

探针只回答「窗内有没有候选」，排序对结论零信息量；而 TEXT 前缀索引（`sub_part=191`）
满足不了 `ORDER BY completed_at, id`，MySQL 下等于对整窗做 filesort 取 1 行，成本落在
**每一轮**（含零候选轮）的第一条探针上。改为
`SELECT id FROM agent_tasks WHERE status='completed' AND completed_at > ? LIMIT 1`：
索引区间首行即停，`FORCE INDEX (idx_tasks_status_completed_id)` 兜底保留。窗口下界谓词
与 `LIMIT 1` 不变，存在性判定语义不变。
