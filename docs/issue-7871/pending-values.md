# Issue #7871 待决策数值（pending-values）

登记来源：PR #4741 架构守护 B2（Critical）——组织仓补拉上限与阶段预算缺五源来源，
按仓库约定先标 `<undecided>` 并登记；定案后回填本表、`docs/issue-7871/spec.md` 与代码注释。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `USER_REPO_ORG_BACKFILL_MAX_ORGS` | `src/domains/mgmt/user/repo_manager.py::_ORG_REPO_BACKFILL_MAX_ORGS_DEFAULT` | `20` | `<undecided>` | 用户组织成员数分布实测；定值前无法判断固定 20 组织截断率 |
| `USER_REPO_ORG_BACKFILL_MAX_PAGES` | `src/domains/mgmt/user/repo_manager.py::_ORG_REPO_BACKFILL_MAX_PAGES_DEFAULT` | `10` | `<undecided>` | 组织仓库分页分布与单页耗时实测；定值前无法判断固定 10 页截断率 |
| `USER_REPO_ORG_BACKFILL_DEADLINE` | `src/domains/mgmt/user/repo_manager.py::_ORG_REPO_BACKFILL_DEADLINE_DEFAULT` | `20.0` | `<undecided>` | 组织补拉阶段端到端耗时实测（当前沿用 `MEMBER_REFRESH_DEADLINE` 20s 占位口径，后者同样缺 provider p95 测量） |