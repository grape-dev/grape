# Issue #7863 实施方案

1. 固化 28 接口基线与 P0/P1/P2 分档。
2. 读取路径去 `db_lock`：mgmt/insight 只读 helper 改走 `kernel.bulk_read.reader`，
   覆盖账号状态、组织/成员、仓库缓存、凭据、平台关系与 dispatch 列表。
3. 列表装配批量化：`_filter_repos` 仅读取本次列表涉及的托管行；
   `credential_health` 批量预取推送目标/bot 凭据/到期日；`/repos/managed`
   批量计算 `has_bot_token` 并跳过列表无关密钥解密。
4. 登录渠道目录：按已取回的 `grape_t_oauth_channels` 行密文判定 configured。
5. 多平台同步：`/repos/sync` 复用并行回源与截止时间。
6. 回归：现有 mgmt/api 测试 + 新增批量/范围装配回归用例；同口径 24h 复测。
