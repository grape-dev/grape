# Task Breakdown: Issue #4374

| # | 任务 | 状态 |
|---|------|------|
| 1 | 心跳容量上报：`metrics_collect.disk_capacity_snapshot`（根分区可用/总量/inode），`HeartbeatBody`/`HeartbeatBodyV2` 字段，服务端落 `disk_reported_at`，只更新非 NULL 列 | 完成 |
| 2 | 迁移 `202611250015`（6 个可空列 + post_check 缺列不盖章，注册式不入冻结老轨；`202611250014` 已被 #4445 占用，两条迁移并存） | 完成 |
| 3 | 水位指标 `insight/observability/node_disk.py`（4 gauge，stale 归零、消失归零、`max_used_percent` 无数据 None） | 完成 |
| 4 | 告警 `deploy/alerts.yml` 90%/95% 两级 + `alerts.py` SEED_RULES 同名 seed_source 对齐 | 完成 |
| 5 | claim 第 ⑦ 级磁盘守卫（`claim` / `claim_by_tag`）：低字节/低 inode/cleanup_failed 拒绝，缺数据/陈旧 fail-open + `grape_claim_skip_disk_total{host,reason}`，日志 60s 节流 | 完成 |
| 6 | `cleanup.py` 归档 bundle / 构建缓存保留上限 + 清理失败置 `cleanup_failed` 摘流 | 完成 |
| 7 | 测试：磁盘采样 / claim 守卫 / 保留上限 / 指标告警 / 迁移 五组用例 | 完成（38 例，已接入 CI） |
| 8 | `make lint` + `scripts/check-arch.py` + 相关回归（repogit / #3482 顺序 / #2245 只读） | 完成（已随 PR #2259 声明） |
| 9 | 建 PR #2259（base=`arch-weekly-11-ljt`）→ Issue 评论 → A2A 交 QA 审查 | 完成 |
| 10 | 同步基线 `arch-weekly-11-ljt`（baf22d4d3）到 `feat/issue-4374`，解决 `routes/runtime.py` 与 #4347 鉴权预算的合并冲突 | 完成（merge e4b7486ce，44 例通过） |
| 11 | PR #2259 复审 Required-1：份数保留去重（删 `SWEEPER_BUNDLE_KEEP`，复用 `worktree_guard._prune_archive_snapshots`）+ 只删 `_SNAPSHOT_NAME_RE` 快照目录 | 完成 |
| 12 | PR #2259 复审 Required-2：字节上限加「每 issue 最新一份」下限 | 完成 |
| 13 | PR #2259 复审 Required-3：构建缓存回收根收窄到 `bun_cache_dir()` | 完成 |
| 14 | PR #2259 复审 Required-4：补 `docs/issue-4374/{spec,plan,task}.md` + 7 个 env 登记 `.env.example`、`help/usage/server-environment-variables.md` | 完成 |
| 15 | PR #2259 复审 Optional（`_iter_reset_archives` 改三层 `listdir`）/ Nit（`node_disk` 脏类型归一入 try） | 完成 |
| 16 | 复审后复跑：`test_issue4374_disk_retention.py`（10 例）、`test_issue4374_disk_claim_guard.py`、`test_issue4374_disk_sampling.py`、`tests/insight/test_issue4374_node_disk_observability.py`、`make lint`、`scripts/check-arch.py` | 完成 |
| 17 | 运维处置：两台 0 字节节点（<sre-runtime-id> / <issue-runtime-id>）摘流 + 清理/扩容 | 待运维（不在代码范围，步骤见 plan.md） |
| 18 | 第四轮复审 Required-1：抽 `_sweep_local_disk_once()`，`sweep_loop` 未持锁分支与 `sweep_once` 持锁分支共用（retention + 摘流不再依赖集群锁），补未持锁用例 | 完成 |
| 19 | 第四轮复审 Required-2：`lint.yml` 新增 step 登记 5 个特性文件 + seed 断言，CI 可复算 39 例 | 完成 |
| 20 | 第四轮复审 Optional：`node_disk._known_keys` 消失 key 归零一次后移出集合，补「归零/移除/重新上报」用例 | 完成 |
| 21 | 第四轮修复后复跑：特性 39 例、迁移共存/回归、`make lint` rc=0、`scripts/check-arch.py` PASS | 完成 |

## Out of Scope（后续迭代）

- #4320：coding 工作区盘满时非原子写截断为 0 字节且无预检；
- #4300 / #4211：issue001 内存塌陷、qa001/issue002 OOM；
- 节点自动扩容 / 云盘在线扩缩（SRE 域）；
- `disk_pressure_state` 之外的持久摘流开关（当前走停进程/节点下线）。