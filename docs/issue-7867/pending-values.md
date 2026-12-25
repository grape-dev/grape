# Issue #7867 待决策数值（pending-values）

登记来源：PR #4567 架构守护 B2 审查（review 213188247）：新增阈值/间隔默认值缺可举证来源，
按仓库约定先标 `<undecided>` 并登记；定案后回填本表与 `docs/issue-7867/spec.md`。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成"最终值"；改值前先补测量。

## 待决策数值

| 环境变量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GRAPE_AUTHZ_SYNC_MIN_COVERAGE` | `src/domains/authz/vcs_role_sync_status.py::_sync_thresholds` | `0.8` | `<undecided>` | 托管仓覆盖率生产基线 + 产品/运维对 enforce 安全门限的确认（当前为工程占位值） |
| `GRAPE_AUTHZ_SYNC_MAX_UNKNOWN_RATIO` | `src/domains/authz/vcs_role_sync_status.py::_sync_thresholds` | `0.2` | `<undecided>` | `vcs_role_state='unknown'` 比例的生产分布与可接受上限测量（当前为工程占位值） |
| `GRAPE_AUTHZ_SYNC_RECONCILE_INTERVAL_SECONDS` | `src/domains/authz/vcs_role_sync_status.py::_sync_thresholds`、`src/domains/authz/vcs_role_sync.py::start_vcs_role_sync_scheduler` | `300` | 业务要求（Issue #7867 验收：时间窗由配置决定，默认 ≤ 5 分钟） | 每周期候选耗时/上游限流预算实测，用于确认 5 分钟上限在 2,798 级候选上可持续 |
| `GRAPE_AUTHZ_SYNC_MAX_AGE_SECONDS` | `src/domains/authz/vcs_role_sync_status.py::_sync_thresholds` | `max(900, interval × 3)` = `900` | 推导值：至少 3 个对账周期（3×300s）未更新即判 stale；下限 900s 沿用 3×interval 同值 | 运维对 stale 告警容忍窗口的确认；修改 interval 时需同步复核 |
| `GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS` | `src/domains/authz/vcs_role_sync.py::start_vcs_role_sync_scheduler` | `60` | `<undecided>` | 启动期对账与业务启动竞争/上游配额影响的测量（当前为避开启动抖动占位值） |
| `GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS` | `src/domains/authz/vcs_role_sync_executor.py::_debounce_seconds` | `1.0` | `<undecided>` | 登录/OAuth 连续触发频次与单次探测耗时的生产分布（当前为防抖占位值） |
| `GRAPE_AUTHZ_SYNC_BATCH_SIZE` | `src/domains/authz/vcs_role_sync_reconcile.py::_reconcile_vcs_roles` | `0`（不截断，整轮处理全部候选） | 边界语义已定：`0` 表示不启用分批；正值按持久化游标轮转分片，避免前 N 个候选饥饿 | 单轮候选耗时/锁持有时间实测后，决定是否需要在生产启用分批及批量大小 |
| `_MEMBER_PENDING_MAX` / `_MEMBER_PENDING_TTL_SECONDS` | `src/domains/authz/vcs_role_sync_member_pending.py` | `500` / `7×24h` | `<undecided>` | 未映射成员事件的实际积压规模与最长等待映射时长测量（当前为有界表占位上界） |