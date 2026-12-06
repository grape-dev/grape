# Issue #6125 — 方案设计（实现版）

## 数据模型

新增表 `grape_t_user_attribution_pending`（归 mgmt 域，迁移 `202612070001`）：

| 列 | 类型 | 说明 |
|----|------|------|
| provider | VARCHAR(32) | 平台（`parse_repo_key` 派生）；无仓库上下文为空串 |
| platform_login | VARCHAR(191) | 平台登录名（actor） |
| repo_key | VARCHAR(191) | 发生 miss 的仓库（回填按仓收敛） |
| miss_count | INTEGER | 累计 miss 次数（唯一键 UPSERT +1） |
| first_seen_at / last_seen_at | VARCHAR(64) | 库内 `datetime('now')` |
| claimed_user_id / claimed_at | VARCHAR | 认领人（新 miss 会清空，重新武装） |
| backfilled_count | INTEGER | 累计回填的需求行数 |
| updated_at | VARCHAR(64) | 末次写入 |

主键 `(provider, platform_login, repo_key)`：认领/回填按前缀扫，UPSERT 冲突目标即主键。
**不建占位账号、不引入 NULL**：`issue.user_id=0` 的兼容语义与 `mine` 查询 `OR user_id=0` 不变。

## 归因链（`_get_user_id_by_gitcode`）

```
① 进程内缓存（正 300s / 负 60s，键 = (provider, login.lower())）
   · 正命中 → 直接返回（并按原 outcome 计数）
   · 负命中 → 返回 None、计 miss、不读库、不写台账
② 身份域 resolve_user_id_by_platform_login  → identity_hit
③ um 两跳（preferring_account → by_column）→ um_hit      ← 移出 db_lock
④ bot actor：repo bot（managed_repos.bot_username）∪ 平台/全局 bot 名单
   → grape_accounts.username 反查 → bot_hit
⑤ 全 miss → 负缓存 + 台账 UPSERT + 指标 miss + WARNING（保留原可追溯文案）
成功命中后：若该登录名有未认领台账行 → 认领 + 回填历史归属 → 指标 pending_claim
```

`db_lock` 在该函数中已整体移除（结构断言：`inspect.getsource` 不含 `with db_lock`）。
mgmt public 原语按拓扑自适应（单库/测试内部自带短锁，三库走自有 DSN），写路径不受影响。

## 回填（跨域写边界）

- 台账读写：`src/domains/mgmt/user/attribution_pending.py`（SQL 登记在 `mgmt/public._ANY_QUERIES`）；
- 历史归属写：`runtime.public.backfill_issue_user_id_by_login(repo_key, login, user_id, limit, max_pages)`
  —— `issue` 归 runtime，mgmt 只决定「回填哪些仓、回填多少」，owner 域收敛；
- 谓词 `user_id IS NULL OR user_id='' OR user_id='0'`（**不用 `user_id=0`**：MySQL 对
  VARCHAR 比较整数会隐式转数字，任何非数字 user_id 都会命中）；
- 候选锁外读、写走 `_any_tx` 短事务；≤100 行/批、≤10 批/仓。

## 指标与告警

`src/kernel/user_attribution_metrics.py`（照 `webhook_metrics.py` 的 `install()` + no-op `record()`）：

```
grape_user_attribution_total{outcome, provider, repo}
outcome ∈ identity_hit | um_hit | bot_hit | miss | pending_claim | other（枚举外归 other）
```

- **用户名永不进 label**（无界基数）；明细落日志与台账表；
- `repo` 是仓库维度（与 `grape_repo_dispatch_busy_total{repo}` /
  `grape_webhook_token_mismatch_total{repo}` 同口径），是 `sum by (repo)` 单仓升级告警的必要维度；
- `deploy/alerts.yml`：`GrapeUserAttributionMissRatioHigh`（provider 15m 比率 >5% 且样本 ≥10）、
  `GrapeUserAttributionMissBurst`（`sum by (repo)` >10/min，for 5m），描述含台账/日志排查路径。

## 依赖方向

`insight/observability`（install）→ `kernel/user_attribution_metrics`（record）←
`runtime/issues_center`；`runtime/issues_center` → `mgmt/public`（台账 + bot 名单）；
`mgmt/user/attribution_pending` → `runtime/public`（回填）。kernel 不反向 import domains（R1）。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 台账写入放大 | 唯一键 UPSERT 累计；负缓存期内不写 |
| 回填批量写压锁 | 锁外取候选、锁内短 UPDATE、≤100/批、≤10 批/仓 |
| 缓存导致新映射延迟生效 | 负缓存 60s；命中即写正缓存并在认领时回填 |
| 指标基数膨胀 | 固定枚举 + provider + repo；username 只落日志/台账 |
| 兼容性 | 不改 `user_id=0` 语义、不建占位账号、不改既有命中路径 |