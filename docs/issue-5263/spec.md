# Spec: Issue #5263 — worktree archive 跨 issue 回收

> 来源：Issue Agent Spec（评论 205888179）·本文为开发侧确认版

## 目标
worker `.grape/archive/` 在既有 per-issue 快照淘汰之外，补齐**跨 issue 维度**回收：
1. **issue 级整目录过期回收（TTL）**：`archive/<issue>/` 目录 mtime 超 N 天（默认 7，
   `GRAPE_WORKTREE_ARCHIVE_TTL_DAYS`）且该 issue 无 queued/running 任务、目录未被
   `/proc/*/cwd` 引用 → 删除整个 issue 目录。
2. **容量兜底**：archive 总量超过所在文件系统容量的固定比例（默认 5%）时，按 issue
   目录 mtime 由旧到新整目录淘汰，直到回落到阈值以下（`shutil.disk_usage`）。
3. **分段统计**：回收量分「per-issue 快照淘汰」与「整目录回收」两段返回/打印。

## 范围（In）
- 保持既有 per-issue 快照淘汰（`_prune_archive_snapshots` / `GRAPE_WORKTREE_ARCHIVE_KEEP`）不变。
- canonical 实现放 `worktree_guard`：`_prune_expired_issue_archives` /
  `_enforce_archive_capacity` + 三重活性校验；sweeper（cleanup.py）与 worker 侧
  housekeeping 脚本复用同一语义（函数返回分段数据，调用方负责打印）。
- issue 目录名兼容 `pr_<num>_<uuid>`（PR 订阅伪 issue_id 形态）与数字 issue 号。
- 删除前校验失败（DB 不可用等真故障）→ 保守跳过（fail-safe 不误删）；缺表
  （worker 无 agent_tasks 概念）→ 视为无活跃任务继续（对齐 cleanup._query_active_task_ids 口径）。

## 范围（Out）
- 不改 bundle 生成格式；不动 housekeeping 的 tmp 段；不做跨机统一清理；
- 不新增 DDL。

## 验收
- 超 TTL 且无活跃任务的 issue 目录被整目录删除；活跃任务在列的 issue 目录保留。
- 目录被 `/proc/*/cwd` 引用（进程 cwd 位于其下）时保留。
- 删除前重读 mtime 复核：窗口期内目录被回写（mtime 变新）→ 跳过。
- 容量超 5% 时按 mtime 由旧到新整目录淘汰回落；活跃/引用保护同样生效。
- 既有测试全绿；新增用例覆盖 TTL 边界、容量阈值、活跃保护、PR 目录命名、mtime 回写。
