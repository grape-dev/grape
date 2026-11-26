# Plan: Issue #4374 — 实现方案

## 模块设计

### 1. 心跳容量上报（`src/domains/runtime/engine/metrics_collect.py` → `routes/runtime.py`）

- `disk_capacity_snapshot()` 采样 `shutil.disk_usage()`：根分区可用字节 / 总量 /
  inode 余量 / inode 总量；任何一项拿不到 → 该字段 `None`（**不上报 0**）。
- `HeartbeatBody` / `HeartbeatBodyV2(HeartbeatBody)` 各加 4 个可选字段；v2 处理函数
  委托 v1 `runtime_heartbeat`，两条主路径都落库。
- 写侧 SQL：`UPDATE runtime_credentials SET ... disk_reported_at=now WHERE 只更新
  非 NULL 列`；`disk_reported_at` 由服务端写（worker 时钟不可信）。最小在线态心跳
  （不含容量字段）不会覆盖已有真实值。

### 2. 迁移 202611250015（`src/domains/runtime/migrations/node_disk_capacity_columns.py`）

> 改号说明：本单迁移最初为 `202611250014`，与基线 #4445（tmp janitor 指标列，
> `tmp_janitor_metrics_columns.py`）重号；基线先合入后本单改为 `202611250015`。
> 两条注册式迁移并存、互不覆盖：`202611250014` 归 #4445，`202611250015` 归本单，
> 各自 `post_check` 只校验自己的列。

- `runtime_credentials` 补 6 列：`disk_avail_bytes` / `disk_total_bytes` /
  `disk_inode_avail` / `disk_inode_total`（BIGINT，可空）、`disk_reported_at`
  （VARCHAR(40)）、`disk_pressure_state`（VARCHAR(32) DEFAULT ''）。
- 走 `register_migration(version="202611250015", kind="safe", post_check=...)`，
  **不写冻结 legacy 轨道**：存量库已盖 legacy-stamp，老轨整段不执行 → 心跳 UPDATE
  每条 1054 Unknown column（#3731/#3773 同形事故）。
- `verify_node_disk_capacity_columns()`：6 列齐全才盖章，缺一列抛错不盖章（下次启动
  重试），避免版本号被盖死而列缺失。

### 3. 水位指标（`src/domains/insight/observability/node_disk.py`）

- `install(registry)` 注册 4 个 gauge（label `host,runtime_id,stale`）；由
  `observability.__init__` 调用。
- `evaluate_rows(rows, now)` 纯函数：可用字节派生 `used_percent`；缺数据 / 超
  `stale_seconds()` → `stale=1` 且数值归零；脏类型（字符串/null 混排）单行降级
  stale，不打断整批（PR #2259 Nit）。
- `collect_node_disk()` 拉取时刷新；`_known_keys` 记录历史序列，消失/切换 stale 变体
  显式归零（对齐 `_apply_source_gauges` 教训）。
- `max_used_percent()` 供平台告警求值：只取非陈旧节点最大值，无数据返回 `None`
  （未知不告警，不拿假值判健康）。

### 4. 告警（`deploy/alerts.yml` + `alerts.py`）

- `GrapeRuntimeDiskPressureWarning`：`max by (host) (grape_runtime_disk_used_percent{stale="0"}) >= 90`，`for 5m`。
- `GrapeRuntimeDiskPressureCritical`：同表达式 `>= 95`。
- SEED_RULES 两组同名 `seed_source`、`level=platform`、`metric=runtime_disk_max_used_percent`；
  用例断言与 yml 双向一致。

### 5. claim 第 ⑦ 级守卫（`src/domains/runtime/engine/service.py`）

- 插在既有 ⑤/⑥ 之后、与被拒语义分层一致的分支（`claim` 与 `claim_by_tag` 共用）：
  `disk_pressure_state=cleanup_failed` → 拒绝；`disk_avail_bytes IS NULL` → 放行；
  上报超 `RUNTIME_DISK_REPORT_STALE_SECONDS` → fail-open + 计数；可用字节 / inode
  低于阈值 → 拒绝。FIFO 模式跳过该任务，bound 引擎 fail-closed。
- 计数 `grape_claim_skip_disk_total{host,reason}`（reason 枚举 low_avail / low_inode /
  stale / cleanup_failed），日志 `claim guard [disk]` 每 task+engine+reason 60s ≤1 条。

### 6. 归档 / 构建缓存保留与摘流（`src/domains/runtime/engine/cleanup.py`）

sweeper 每轮末尾调 `sweep_disk_retention_once()`：

- `_iter_reset_archives()` 只走固定层级（`<provider>/<owner>/<repo>/.grape` 与旧
  `<owner>/<repo>/.grape`）三层 `listdir`，不再对含活跃 worktree 的工作区做无深度限制
  `os.walk`（PR #2259 Optional）。
- 份数保留**只**由 `worktree_guard._prune_archive_snapshots()` 执行，sweeper 直接复用
  （唯一开关 `GRAPE_WORKTREE_ARCHIVE_KEEP`）；快照集合统一取
  `worktree_guard.archive_snapshot_dirs()`（`_SNAPSHOT_NAME_RE` 命中），bundle/patch/
  manifest 文件与运维手工目录不删。
- 全局字节上限 `SWEEPER_BUNDLE_MAX_BYTES`：按 mtime 旧→新回收，**每 issue 最新一份
  永不删除**（bundle 是 reset 后未推送 commit / 未提交改动 / 未跟踪文件的唯一副本；
  宁超上限不丢副本，超限时打 info 说明停在每 issue 下限）。
- 构建缓存回收根 = `bun_cache_dir()`（`~/.cache/grape/bun-compile`，
  `GRAPE_BUN_CACHE_DIR`/`SWEEPER_BUILD_CACHE_ROOT` 可覆盖），按条目最旧优先回收；
  不再取父目录 `~/.cache/grape`（会误删其它缓存且把整个 bun-compile 一次删掉）。
- 任一轮失败 → `_mark_local_disk_pressure("cleanup_failed")`（只匹配本机
  `device_name`）→ 守卫摘流；成功 → 写回 `''` 恢复可调度。
- **锁无关执行**（PR #2259 第四轮 R1）：回收与摘流封装为
  `_sweep_local_disk_once()`，`sweep_loop` 的「未抢到 `grape:sweeper:merged`」分支与
  `sweep_once` 持锁分支都调用（与 `_sweep_local_tmp_once` 同位置同语义）。`SWEEPER_LOCK_MODE=own`
  下每轮只有一台节点持锁，非持锁节点也必须照跑本机回收并置 `cleanup_failed`，否则
  盘满节点在自己那一轮之外仍被 claim——正是本 Issue 要消除的静默降级。

## PR #2259 复审修复（第一至三轮）

| QA 项 | 修复 |
|---|---|
| Required-1 份数保留重复实现 / 未按正则过滤 | 删除 `SWEEPER_BUNDLE_KEEP` 与 sweeper 自建 keep 循环，改为复用 `worktree_guard._prune_archive_snapshots`；新增 `archive_snapshot_dirs()` 统一快照集合，sweeper 只处理 `_SNAPSHOT_NAME_RE` 目录 |
| Required-2 字节上限无下限 | 字节回收对「每 issue 最新一份」设保护位，跳过删除；新增两 issue 单份全保留 / 多 issue 混合回收用例 |
| Required-3 回收根取父目录 | `_build_cache_root()` 返回 `bun_cache_dir()`；新增「父目录其它缓存不被删、只删 bun 缓存条目」用例 |
| Required-4 缺 issue 文档 | 本目录 `spec.md` / `plan.md` / `task.md`；7 项 env 登记 `.env.example` 与 `help/usage/server-environment-variables.md` |
| Optional 无深度限制递归 | `_iter_reset_archives` 改三层 `listdir` |
| Nit `float(total or 0)` | 类型归一移入 try，单行脏数据降级 stale 不影响整批；补用例 |

## PR #2259 第四轮复审修复（本轮）

| QA 项 | 修复 |
|---|---|
| Required-1 `cleanup.py:1565-1570` 节点本地回收/摘流只在集群锁内执行 | 抽 `_sweep_local_disk_once()`（retention + `cleanup_failed` 摘流标记），`sweep_loop` 未持锁分支与 `sweep_once` 持锁分支共用同一实现；新增用例 monkeypatch `_ReplicaLock.acquire`=False，断言未持锁仍回收 bundle/构建缓存并置 `cleanup_failed`（同源教训见 `_sweep_local_tmp_once` / Issue #4445，已写入函数 docstring） |
| Required-2 新增 35 例未接入任何 CI job | `.github/workflows/lint.yml` 新增 step「Node disk waterline / retention / claim guard regression (issue #4374)」，显式登记 5 个特性文件 + `test_obs_alerts.py::test_seed_rules_idempotent_and_levels`，PR 描述计数在 CI 可复算 |
| Optional `node_disk._known_keys` 只增不减 | 本轮消失的 `(host, runtime_id)` 先按既有语义写一次 stale=1 归零，随后移出集合；重新上报时由 `update(current)` 重新纳入（新增用例覆盖归零、移除、恢复） |

## 测试方案

- `tests/runtime/test_issue4374_disk_sampling.py`：采样字段、NULL 不上报、心跳只更新
  非 NULL 列、服务端写 `disk_reported_at`、0 字节可落库。
- `tests/runtime/test_issue4374_disk_claim_guard.py`：低字节/低 inode/cleanup_failed
  拒绝、缺数据与陈旧 fail-open + 计数、FIFO 跳过与 bound fail-closed、节流日志、reason 枚举。
- `tests/runtime/test_issue4374_disk_retention.py`（本轮扩到 12 例）：canonical 份数保留、
  非快照目录不删、字节上限最旧优先、每 issue 最新一份下限、构建缓存根与父目录隔离、
  失败摘流 / 成功恢复、未持锁分支仍回收并摘流（`_ReplicaLock.acquire=False`）、
  `_sweep_local_disk_once` 异常不外抛。
- `tests/insight/test_issue4374_node_disk_observability.py`（本轮扩到 7 例）：used% 派生、
  stale 归零、消失归零、消失 key 归零后移出 `_known_keys` 且恢复上报仍可写回、
  `max_used_percent` 无数据 None、脏类型降级、SEED_RULES 与 yml 对齐。
- 迁移用例在 `tests/runtime` 既有迁移套件内覆盖「列不全不盖章」。

## 摘流与恢复（运维步骤）

1. **摘流（立即生效）**：在 runtime 库把目标节点凭据置 `cleanup_failed`：
   ```sql
   UPDATE runtime_credentials SET disk_pressure_state='cleanup_failed'
    WHERE device_name='ecs-grape-worker-sre-001-0002';
   ```
   claim 守卫读到即拒绝该节点（`grape_claim_skip_disk_total{reason="cleanup_failed"}`）。
   ⚠️ 该列**不是持久开关**：节点自身 sweeper 清理成功会把该列写回空串，因此长期摘流
   需配合停 worker 进程 / 节点下线（`disk_pressure_state` 只用于「清理失败自动摘流」）。
2. **定位占用**（节点上）：`du -xh --max-depth=1 / | sort -h | tail -20`；
   重点看 `~/.cache/grape/bun-compile`、`/tmp` 残留、
   `$WORKSPACE_DIR/<provider>/<owner>/<repo>/.grape/archive`（bundle 快照）、worktree。
3. **触发回收**：sweeper 每 15min 一轮，`sweep_once` 末尾执行 `sweep_disk_retention_once`
   （bundle 字节上限 + 构建缓存字节上限 + 每 issue 份数保留）。需要立即生效时重启
   worker 进程（或等到下一轮），回收成功会自动写回可调度状态。
4. **核对**：
   ```bash
   curl -s localhost:<api_port>/metrics | grep -E 'grape_runtime_disk_(avail_bytes|used_percent)'
   curl -s localhost:<api_port>/metrics | grep grape_claim_skip_disk_total
   ```
   ```sql
   SELECT device_name, disk_avail_bytes, disk_inode_avail, disk_reported_at, disk_pressure_state
     FROM runtime_credentials WHERE device_name='ecs-grape-worker-sre-001-0002';
   ```
5. **恢复**：扩容或清理到 `disk_avail_bytes >= RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES`
   （默认 2 GiB）且 inode 足够后，下一轮 sweeper 成功即自动清除 `cleanup_failed`；
   也可手动 `UPDATE runtime_credentials SET disk_pressure_state='' WHERE ...`。

## 迁移与回滚

- 前滚：启动时 `202611250015` 幂等补 6 列，`post_check` 齐全才在
  `grape_t_schema_migrations` 盖章。
- 回滚代码（保留列）：新列可空且旧代码不引用 → 直接回退部署即可，无数据副作用。
- 回滚列（彻底回退）：先回退代码（否则心跳 UPDATE 会 1054），再
  ```sql
  ALTER TABLE runtime_credentials
    DROP COLUMN disk_avail_bytes, DROP COLUMN disk_total_bytes,
    DROP COLUMN disk_inode_avail, DROP COLUMN disk_inode_total,
    DROP COLUMN disk_reported_at,   DROP COLUMN disk_pressure_state;
  DELETE FROM grape_t_schema_migrations WHERE version='202611250015';
  ```
  必须同时删台账行：只删列不删版本 → 迁移被判定「已执行」永久跳过，心跳回到 1054。

## 风险与缓解

- **滚动升级期旧 worker 无容量数据**：守卫对缺数据/陈旧 fail-open + 计数，不停派旧节点；
- **多 worker 共享 db_lock**：守卫只读判定、不写库，跳过日志 60s 节流，避免 claim 轮询刷屏；
- **每 issue 最新一份下限**：磁盘极端压力下可能仍高于 `SWEEPER_BUNDLE_MAX_BYTES`，
  以 info 日志显式说明，交由人工扩容（丢未推送改动的代价高于超限）；
- **手工置 cleanup_failed 被 sweeper 清除**：已在摘流步骤明确说明，长期摘流走
  停进程/下线，不依赖该列。