# Issue #8037 数值决策记录（pending-values）

登记来源：PR #4745 复审——`src/kernel/archive_limits.py` 中模板归档与插件包共用的
条目数上限、重定向跳数上限及模板源压缩包体积上限缺少可举证来源，曾登记为
`<undecided>`。2026-12-28 维护人明确拍板保留当前运行值，按五源中的「明确业务要求」
定案（见下表 rationale），不再是待决策占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量或由维护人拍板。

## 已拍板数值（维护人 2026-12-28 确认保留）

| 环境变量 / 常量 | 位置 | 运行值 | 状态 | 决策依据 / 复核条件 |
|---|---|---|---|---|
| `TARBALL_MAX_MEMBERS` / `PLUGIN_MAX_PACKAGE_ENTRIES`（常量 `DEFAULT_MAX_ARCHIVE_ENTRIES`） | `src/kernel/archive_limits.py` | `10000` | 已拍板保留 | 维护人确认 10000 足以覆盖正常模板/插件包条目数，并保留恶意归档拒绝边界；复核触发：正常包解开后条目数接近 10000 或出现解压失败 |
| `TARBALL_MAX_REDIRECTS`（常量 `DEFAULT_MAX_REDIRECTS`） | `src/kernel/archive_limits.py` | `5` | 已拍板保留 | 维护人确认 5 跳可覆盖模板源常见认证/镜像跳转并阻断循环重定向；复核触发：合法源重定向链接近 5 跳 |
| `TARBALL_MAX_DOWNLOAD_BYTES` / `TARBALL_MAX_EXTRACT_BYTES` | `src/kernel/archive_limits.py` | `100 × 1024 × 1024` | 已拍板保留 | 维护人确认沿用仓库既有插件包解压 100MB 口径（`PLUGIN_MAX_EXTRACT_BYTES` 先例）；复核触发：模板源归档体积或解压总量 p99 超过 100MB |
| `PLUGIN_MAX_EXTRACT_BYTES` | `src/kernel/archive_limits.py` | `100 × 1024 × 1024` | 已拍板保留 | 同上，维护人确认沿用既有 100MB 解压口径 |
| `_USER_STATUS_CACHE_MAX_ENTRIES` | `src/api/deps.py` | `4096` | 已拍板保留 | 维护人确认沿用仓库同量级缓存上限先例（`src/api/session_repo_scope.py` `DEFAULT_CACHE_MAX=4096`），限制无界增长；复核触发：活跃 uid 工作集或内存监控接近边界 |
| `_USER_STATUS_CACHE_TTL_SECONDS` | `src/api/deps.py` | `5.0` | 已拍板保留 | 维护人确认保持 origin/dev 原有 5 秒缓存 TTL 行为，不回退认证状态延迟；复核触发：账号禁用/会话吊销可见延迟需求变化 |

> 维护人决策记录：2026-12-28 维护人明确确认按当前值保留，并补充上述决策依据与复核条件。