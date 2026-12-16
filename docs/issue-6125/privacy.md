# 归属待认领台账：隐私口径与保留期（Issue #6125）

架构守卫 C1 对本表提出：`grape_t_user_attribution_pending` 以明文 `platform_login` 作主键
组成部分，并以明文存 `claimed_user_id`。本文登记豁免依据与保留期口径，供运维与合入评审引用。

## 事实

| 项 | 现状 | 依据 |
|---|---|---|
| `platform_login` 明文 | 认领/回填按 `(provider, platform_login)` 前缀扫描，加密后无法定位 | `src/domains/mgmt/user/attribution_pending.py` 的 `unclaimed_rows` / `_mark_backfilled` |
| 同名字段在其他表 | `external_identities`、`unified_user_mapping`（`gitcode_user` / `github_login` 列）等存量表亦明文存放同名登录名 | 存量基线，本表未新增敏感面 |
| `claimed_user_id` | 平台内部整数用户 id，非口令/令牌/凭据 | `issue.user_id` 同域语义 |
| 暴露面 | 无对外接口、无页面展示；仅归属解析与回填两条内部路径读写 | `src/domains/mgmt/public/__init__.py` public 原语 |

## 豁免依据（建议口径，待合入评审确认）

本表定位为**内部定位索引**：留存「曾经 miss 过的登录名 + 仓」用于日后回填，不承载用户资料
展示。加密 `platform_login` 会使回填能力失效（主键前缀无法命中），而登录名在身份域已是
明文基线，故按豁免处理，而不是加密落库。

若后续要求加密，改造路径需同步改：主键结构（改为哈希前缀 + 明文列分离）、`unclaimed_rows`
定位、`_mark_backfilled` 谓词、`tests/mgmt/test_issue_6125_backfill_audit.py`。

## 保留期（`<undecided>`）

- 当前行只增不删：认领完成的行仍留在表里（`backfilled_count` 供核对）。
- 清理窗口与触发条件缺生产积压规模实测，不在此拍数；运维给出「行数/月」与「可接受回溯天数」
  后再定阈值，并补一条按 `claimed_at` / `last_seen_at` 的定期清理任务。
- 在此之前，表规模上限 ≈ 登录名基数 × 仓数量，生产 1 小时 12 条 miss 量级不构成压力。