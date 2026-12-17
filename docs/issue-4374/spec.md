# Spec: Issue #4374 — 节点磁盘水位、claim 派发预检与归档/缓存保留上限

来源：Issue #4374 原始描述（生产 Prometheus/Loki 实测，2026-11-25 15:00 CST）。
本文件是 coding 侧的落地摘要与阈值口径存档，便于后续调参与复盘核对。

## Objective

把「worker 节点根分区写满」从**静默降级**（任务内部撞 ENOSPC、平台无感知）变成
**可见 + 可派发拦截**：

1. 节点级磁盘容量上报与水位指标 + 90%/95% 两级告警；
2. claim 派发前容量预检（可用字节 / inode / 清理失败态），把任务挡在必败节点之外；
3. 归档 bundle 与 bun 构建缓存设保留上限并自动回收，清理失败则摘流本节点。

## 事故现状（缺陷）

| 节点 | 根分区可用 | 事实 |
|---|---|---|
| `<worker-node-sre-a>` | **0 字节** | 24h 曲线每采样点均为 0，且 5 个引擎（opencode/codearts/hermes/codex/aishell）仍在接单 |
| `<worker-node-issue-a>` | **0 字节** | 24h 内反复见底后恒 0 |
| `<worker-node-coding-a>` | 0.48 GB | 14:41 曾为 0 |

- QA 任务 `t_a6f4772749cf`（seq=109297）在 reasoning 里留下 `No space left on device`
  → 依赖安装与全量套件验证中断，任务无法给出有效审查结论；
- 24h Loki：`No space left on device` 4 条、`ENOSPC` 18 条；
- 平台侧**没有任何节点级磁盘序列与告警**：`/metrics` 无 worker 容量指标，告警中心
  0 条 disk 规则，盘满节点照常被 claim，任务被派上去后才失败并消耗重试。

结构性缺口（非单纯运维清理）：worktree/bundle 清理路径无保留上限（#4204 已关闭但
策略仍缺）、盘满写文件被截断无预检（#4320）、节点容量与水位无人治理。

## 期望行为

1. **容量上报**：worker 心跳上报根分区绝对可用字节、总量、inode 余量/总量
   （百分比不足以区分「41 GB 盘 95%」与「2 GB 可用」），落 `runtime_credentials`
   六个可空列（迁移 202611250015）；`disk_reported_at` 由**服务端**写 now
   （worker 时钟不可信）。心跳只更新非 NULL 列，旧 worker/最小在线态心跳不得把已有
   真实值刷成 0。
2. **水位指标**（拉取时采样，无新链路）：`grape_runtime_disk_avail_bytes` /
   `_total_bytes` / `_used_percent` / `_inode_avail`，label `host,runtime_id,stale`。
   上报超过 `RUNTIME_DISK_REPORT_STALE_SECONDS`（默认 120s）或本轮缺失 →
   `stale="1"` 且数值归零（不拿旧值伪装健康）；消失的 runtime 显式归零。
3. **两级告警**：`GrapeRuntimeDiskPressureWarning`（`used_percent{stale="0"} >= 90`，
   `for 5m`）/ `GrapeRuntimeDiskPressureCritical`（`>= 95`），`deploy/alerts.yml`
   与 `alerts.py` SEED_RULES 同名 seed_source 双向对齐。
4. **派发预检**（claim 第 ⑦ 级守卫）：可用字节 `< RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES`
   （默认 2 GiB）或 inode 余量 `< RUNTIME_CLAIM_MIN_INODE_AVAIL`（默认 1000）或
   `disk_pressure_state=cleanup_failed` → 拒绝该节点：FIFO 跳过该任务，bound
   引擎 fail-closed。**缺数据 / 上报陈旧 → fail-open 并计数**（滚动升级期间不得
   把旧节点全停派）。
5. **回收与摘流**：归档 bundle 全局字节上限、bun 构建缓存字节上限（默认各 2 GiB）；
   每 issue 归档快照份数保留沿用 `GRAPE_WORKTREE_ARCHIVE_KEEP`（默认 10）。任一轮
   回收失败 → 本节点凭据置 `disk_pressure_state=cleanup_failed` → 守卫摘流；
   下一次成功回收自动清除恢复可调度。

## Scope

- In：心跳容量字段 + 迁移；`insight/observability/node_disk.py` 指标；`deploy/alerts.yml`
  与 `alerts.py` 两级规则；`runtime/service.py` claim 守卫；`runtime/engine/cleanup.py`
  保留上限与摘流；`kernel/claim_disk_metrics.py` 跳过计数；`tests/{runtime,insight}/`。
- Out：云盘扩容/清理（运维动作，见 plan.md §摘流与恢复）；#4320（盘满非原子写截断）与
  #4300/#4211（内存/OOM）自身修复；进程内告警通道改造。

## 阈值与 env 口径（7 项，代码默认值即 spec 口径）

| env | 默认 | 依据 |
|---|---|---|
| `RUNTIME_DISK_REPORT_STALE_SECONDS` | `120` | 心跳间隔 ≤10s，两轮缺失即视为不可信，避免旧值伪装健康 |
| `RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES` | `2147483648`（2 GiB） | Issue 建议 2 GB；实测一次 coding/QA 任务依赖安装 + 构建峰值在 GB 量级，2 GiB 为「必败」判定下限 |
| `RUNTIME_CLAIM_MIN_INODE_AVAIL` | `1000` | 事故节点 inode 余量 150 万+（字节级写满），inode 守卫只兜小文件耗尽型，阈值取 1000 防误伤 |
| `GRAPE_WORKTREE_ARCHIVE_KEEP` | `10` | **已有**开关（#752/#4204 复盘），本 Issue 后为唯一份数保留口径 |
| `SWEEPER_BUNDLE_MAX_BYTES` | `2147483648`（2 GiB，`0`=关闭） | 单份体积由未推送提交链与未跟踪文件决定（Issue #4745 起 bundle 不再打包整段历史）；归档完成时同值水位先于 sweeper 生效，sweeper 只兜底 |
| `SWEEPER_BUILD_CACHE_MAX_BYTES` | `2147483648`（2 GiB，`0`=关闭） | bun 编译缓存可重建，超限按条目回收；不再继承「整目录删除」语义 |
| `SWEEPER_BUILD_CACHE_ROOT` | 空 → `bun_cache_dir()`（`~/.cache/grape/bun-compile`） | 回收根必须是最内层缓存目录；父目录 `~/.cache/grape` 还有其它缓存 |

**已移除**：`SWEEPER_BUNDLE_KEEP`（PR #2259 QA Required-1：与
`GRAPE_WORKTREE_ARCHIVE_KEEP` 是同一策略的两个开关，必然分叉）。份数保留只由
`worktree_guard._prune_archive_snapshots` 实现，sweeper 复用该函数。

## Acceptance Criteria

- [x] 心跳上报 6 个容量列；迁移 202611250015 注册式补齐（可空列 + post_check 缺列不盖章），
      旧 worker 不改写真实值；显式 0 字节可用能落库；
- [x] 4 个水位 gauge 暴露，陈旧/消失序列归零，`max_used_percent` 无数据返回 `None`；
- [x] 90%/95% 两级规则在 `deploy/alerts.yml` 与 SEED_RULES 同名 seed_source 对齐；
- [x] claim 第 ⑦ 级守卫：低字节/低 inode/cleanup_failed 拒绝，缺数据/陈旧 fail-open 并计数，
      `grape_claim_skip_disk_total{host,reason}` reason 走枚举，跳过日志 ≤1 条/60s；
- [x] 归档回收集中到 canonical 实现：份数保留唯一开关、只删 `_SNAPSHOT_NAME_RE` 快照目录、
      字节上限保留「每 issue 最新一份」下限；构建缓存回收根 = `bun_cache_dir()`；
- [x] 回收失败 → `cleanup_failed` 摘流，成功 → 恢复；
- [x] `docs/issue-4374/{spec,task,plan}.md` + `.env.example`/`help/usage` 登记新增 env；
- [x] 用例：`tests/runtime/test_issue4374_disk_sampling.py`、`test_issue4374_disk_claim_guard.py`、
      `test_issue4374_disk_retention.py`、`tests/insight/test_issue4374_node_disk_observability.py`；
      `make lint`、`scripts/check-arch.py` 通过；
- [ ] 线上验收：两台 0 字节节点摘流 + 清理/扩容后恢复可调度；1 周内 disk 相关 alert 有真实
      触发记录且无 ENOSPC 任务失败。