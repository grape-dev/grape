# Issue #8031 待决策数值（pending-values）

登记来源：PR #4741 复审（QA/架构守护 B2 Critical）——`vcs_role_sync.py` 新增有界线程池
并发 worker 数 `_ASYNC_WORKERS = 4` 缺少五源来源，已改为环境变量可覆盖并在此登记
`<undecided>`；定案后回填本表与代码注释，并移除 `<undecided>` 占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GRAPE_AUTHZ_SYNC_ASYNC_WORKERS` | `src/domains/authz/vcs_role_sync_executor.py::_ASYNC_WORKERS_DEFAULT` | `4` | `<undecided>` | vcs 角色同步触发面（webhook 成员事件 / 登录回灌 / 组织绑定）的并发在途量与上游探测 p95 时延实测，以及线程池排队与上游限流边界；定值前无法判断 4 路是否打满上游或长期闲置 |