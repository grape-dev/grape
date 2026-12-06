# Issue #6125 — 需求（Spec 落地版）

## 目标

消除 webhook 事件归属丢号：`_get_user_id_by_gitcode`（`src/domains/runtime/issues_center.py`）
两跳解析（身份域 `external_identities` → `unified_user_mapping` provider 列）全 miss 时，
`issue.user_id` 不再**永久**落 0，而是留下可追溯、可回填的归属记录；机器人账号自身触发的
事件能命中归属；miss/命中比例成为平台指标与告警口径；该查询不再在 `db_lock` 临界区内往返。

## 现状（实现前，基线 arch-weekly-11-ljt）

- 归因链：`resolve_user_id_by_platform_login(provider, login)` →（miss）`with db_lock:`
  `mapping_user_id_preferring_account` → `mapping_user_id_by_column` → 仍 miss 仅一行
  WARNING 返回 `None`；调用方 `ensure_issue_task` 把 `None` 写成 `user_id=0`。
- 生产 1 小时 12 条 miss：普通用户（xorgs / qinerzqwe / AEchihiro / w3282568281）、
  7 个 `gcw_*` 机器人账号、以及触发机器人自身。
- 该查询整段在全局 `db_lock` 内（与 #5164 根因同源）。

## 期望行为

1. miss → 「待认领台账」累计一行（provider / 平台登录名 / 仓库 / 次数 / 首末次时间），
   该登录名后续解析成功时自动认领并回填历史 `issue.user_id`（≤100 行/批）；
2. 机器人 actor（仓库/平台 bot 名单）→ 按平台 bot 账号命中归属，不硬编码用户名；
3. `grape_user_attribution_total{outcome,provider,repo}` 可查，用户名不进 label；
   `deploy/alerts.yml` 两条告警（provider 比率 + 单仓 burst）；
4. 归因读路径全部在 `db_lock` 之外，负缓存 TTL 60s（同 login 二次 miss 不再读库）；
5. 既有 identity-first / um 兜底语义与 `mine` 的 `user_id=? OR user_id=0` 兼容口径不变。

## 验收标准

- [x] miss 在台账留行（provider/login/repo/次数/首末次），登录后历史归属被回填
- [x] bot actor 事件归属命中（用例以 repo bot / 平台 bot 名单为输入）
- [x] `grape_user_attribution_total{outcome,provider,repo}` 可查；label 不含 username
- [x] `deploy/alerts.yml` 新增 `GrapeUserAttributionMissRatioHigh` 与
      `GrapeUserAttributionMissBurst`（`sum by (repo)`，描述含排查路径）
- [x] 归因 DB 读不在 `db_lock` 内（结构断言 + 行为断言），负/正缓存 TTL 生效
- [x] 既有 identity-first / um 兜底用例保持（新增用例见
      `tests/runtime/test_issue_6125_user_attribution.py`）

## Out of Scope

#4486 下游派发本体、#5164 全局锁治理、双 id 归并、为未映射登录名自动建号。