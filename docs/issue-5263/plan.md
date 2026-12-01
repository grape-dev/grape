# Plan: Issue #5263 — worktree archive 跨 issue 回收

## 设计

### 1. canonical：worktree_guard 新增「issue 目录级」回收器

新增常量与 env 读取（与 `_archive_keep_limit()` 并列）：

- `_ARCHIVE_TTL_DAYS_DEFAULT = 7`；`_archive_ttl_days()` 读
  `GRAPE_WORKTREE_ARCHIVE_TTL_DAYS`（非法/空回落 7，<=0 视为关闭 TTL 段）。
- `_ARCHIVE_CAPACITY_RATIO_DEFAULT = 0.05`；`_archive_capacity_ratio()` 读
  `GRAPE_WORKTREE_ARCHIVE_CAPACITY_RATIO`（语义=archive 占 `shutil.disk_usage`
  total 的比例上限；非法/空回落 0.05，<=0 视为关闭容量段）。

**活跃任务判定 `_active_issue_keys() -> (ok, set[str])`**：
`src.kernel.bulk_read.reader()`（免 db_lock，对齐 cleanup._query_active_task_ids）
查 `SELECT DISTINCT issue_id FROM agent_tasks WHERE status IN ('queued','dispatched','running')`。
归一 key：`#5` → `5`、`#pr_12_<uuid>` → `pr_12_<uuid>`（`lstrip('#')`）。
缺表（missing_schema）→ `(True, set())`；其它异常 → `(False, set())`（fail-closed，
调用方本轮不删任何目录）。状态集合沿用仓内既定口径 `('queued','dispatched','running')`
——Spec 文字写 queued/running，仓内「活跃」语义一贯含 dispatched（认领但未建会话），
少列会让「已派发未建会话」的 issue 被误删。

**/proc 引用判定 `_archive_dir_in_use(path) -> bool`**：遍历 `/proc/[0-9]+/cwd`
symlink（realpath），目标位于 `path` 之下（含等于）→ 在用。任何 OS/权限异常 →
False 是不安全的，必须按「在用」处理（保守跳过）；扫描目录本身缺失（非 Linux）→
按「无引用」处理但该环境本就不部署 worker 侧回收。

**三重校验 `_archive_dir_deletable(dir, mtime_seen, active_keys, now) -> (bool, reason)`**
（TTL 与容量两路共用，删除前逐目录执行）：
1. 目录名（issue key）不在 active_keys；
2. `_archive_dir_in_use(dir)` 为 False；
3. 删除前重读 `os.path.getmtime(dir)` 与快照时一致（窗口期内被回写 → mtime 变新 → 跳过）。
任一不满足 → 跳过并计数（skipped_active / skipped_in_use / skipped_touched）。

**`_prune_expired_issue_archives(archive_root, ttl_days=None, active=None, now=None) -> (dirs, bytes)`**：
遍历 archive_root 下一层目录（issue 目录：数字或 `pr_*` 形态，跳过其它），mtime 超
TTL → 过三重校验 → `shutil.rmtree`。返回删除目录数与回收字节数。

**`_enforce_archive_capacity(archive_root, ratio=None, active=None, now=None) -> (dirs, bytes)`**：
`shutil.disk_usage(archive_root)` 取 total；archive 一层 issue 目录 mtime 升序排列，
若 `sum(sizes) > ratio*total` 则由旧到新整目录淘汰（逐个过三重校验），直到回落
阈值以下或无可删目录。返回删除目录数与回收字节数。

**公开入口 `archive_recycle_once(archive_root) -> dict`**：
先 TTL 后容量，返回
`{"ttl_dirs", "ttl_bytes", "cap_dirs", "cap_bytes", "skipped_active", "skipped_in_use",
 "skipped_touched", "failed", "active_probe_ok"}`——housekeeping/sweeper 分段打印
「per-issue 快照淘汰」与「整目录 TTL/容量回收」两段用同一份数据。

### 2. sweeper 接线（repo 侧驻留回收）

`cleanup.py` 新增 `_prune_issue_archive_retention(workspace)`：对
`_iter_reset_archives` 收集到的 archive root 去重，逐 root 先
`worktree_guard._prune_archive_snapshots`（已有，per-issue 段）再
`worktree_guard.archive_recycle_once`（整目录段），返回
`(per_issue_n, per_issue_bytes, dir_n, dir_bytes)`；挂进 `sweep_disk_retention_once`
的 retention 列表。日志分两段：
`worktree archive per-issue snapshots pruned XMB n=N` 与
`worktree archive issue dirs pruned YMB n=M (ttl=A capacity=B)`。

### 3. worker housekeeping 脚本（部署侧）

`/usr/local/bin/grape-housekeeping.py` 在 worker 机上，不在本仓——其 archive 段改为
调用 `archive_recycle_once` 同一语义并分段打印的工作由 SRE 在发布环节同步
（Affected Modules 已声明；本 PR 提供可 import 的 canonical 实现与分段返回值契约，
脚本侧改动随部署线同步）。PR body/评论如实披露该边界。

### 4. 测试（tests/runtime/test_issue_5263_archive_recycle.py）

- TTL 边界：6.9 天保留 / 7.1 天删除；TTL=0 关闭。
- PR 目录命名：`pr_2125_<uuid>` 同样按 TTL 删除。
- 活跃保护：issue 在 active set → 保留（TTL 与容量两路）。
- 探测失败保护：`_active_issue_keys` 探测异常 → 本轮 0 删除。
- /proc 引用：monkeypatch `_archive_dir_in_use` 为 True → 保留（不依赖真进程）。
- mtime 回写：删除窗口内 mtime 变新 → 跳过（skipped_touched）。
- 容量兜底：构造超 ratio 的目录集合，由旧到新淘汰到阈值内；活跃/引用目录被跳过后
  继续淘汰次旧目录。
- per-issue 段不变：`_prune_archive_snapshots` 语义回归（既有测试覆盖）。
- sweeper 分段返回：`_prune_issue_archive_retention` 两段数据独立可断言。

## 提交拆分（TDD 红→绿）
1. test(#5263): 跨 issue TTL/容量回收失败测试（红）
2. feat(#5263): worktree_guard TTL/容量整目录回收 + 三重活性校验（绿）
3. feat(#5263): sweeper 接线分段统计与两段日志（红→绿并入）
