# Plan: Issue #4745

## 根因
1. `repogit.bundle_create` 执行 `git bundle create <path> HEAD`：打包 HEAD 可达的完整
   历史，与工作区是否干净无关。干净基线 worktree（仅平台物化目录触发归档）每次
   reset 都复制整段历史，单份约等于仓库历史体积（本仓实测 ~103MB）。
2. 保留策略只有 per-issue `keep=10`；sweeper 的字节上限默认 2GB 且按轮执行，
   归档路径本身无水位约束。

## 方案
- `bundle_create` 增加 `exclude_remotes`：`HEAD --not --remotes`，只打包远端不可达
  提交。`unpushed_commits` 判定范围为空时跳过 bundle（dirty/untracked 已由
  `dirty.patch` 与快照保全），记录 `bundle_created=false`；该结果同时作为记录的
  `unpushed_count`，使记录与 bundle 范围一致。
- `worktree_guard` 归档成功后调用 `_prune_archive_to_watermark`：扫描单仓 archive
  根下所有 issue 快照，按 mtime 最老优先删除，直到总量 ≤ 阈值；每个 issue 最新
  快照受保护。阈值 = `min(显式 SWEEPER_BUNDLE_MAX_BYTES 或默认 1024MB,
  可用空间 5%)`，env 设得再大也受可用空间约束。
- `latest_archived_bundle` 优先且仅信任 reset record：record 指向的 bundle 不存在
  时返回空，避免脏改动归档后回落到更旧的 bundle 重放旧提交。

## 取舍
- 增量 bundle 依赖远端提交作为 prerequisite；父仓共享对象库仍持有它们，恢复与
  `bundle verify` 可用。远端引用缺失时退回全量 bundle（可观测）。
