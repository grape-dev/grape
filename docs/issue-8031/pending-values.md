# Issue #8031 待决策数值（pending-values）

登记来源：PR #4741 复审（QA/架构守护 B2 Critical）——`vcs_role_sync.py` 新增有界线程池
并发 worker 数 `_ASYNC_WORKERS = 4` 缺少五源来源，已改为环境变量可覆盖并在此登记
`<undecided>`；定案后回填本表与代码注释，并移除 `<undecided>` 占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 / 常量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GRAPE_AUTHZ_SYNC_ASYNC_WORKERS` | `src/domains/authz/vcs_role_sync_executor.py::_ASYNC_WORKERS_DEFAULT` | `4` | `<undecided>` | vcs 角色同步触发面（webhook 成员事件 / 登录回灌 / 组织绑定）的并发在途量与上游探测 p95 时延实测，以及线程池排队与上游限流边界；定值前无法判断 4 路是否打满上游或长期闲置 |
| `GRAPE_AUTHZ_WEBHOOK_BATCH_SIZE` | `src/domains/authz/vcs_role_sync_webhook.py::_WEBHOOK_EVENT_BATCH_DEFAULT` | `200` | `<undecided>` | mgmt 侧 webhook 事件消费的单轮批量大小需按生产事件峰值、单条处理耗时与对账周期内可消费积压实测确定；当前为工程占位值 |
| `GRAPE_AUTHZ_WEBHOOK_EVENT_MAX_ATTEMPTS` | `src/domains/authz/vcs_role_sync_webhook.py::_WEBHOOK_EVENT_MAX_ATTEMPTS_DEFAULT` | `3` | `<undecided>` | 毒事件重试上限需按对账周期、单条处理耗时与人工介入时延实测确定；当前为工程占位值 |
| `KEY_EDITOR_HIGHLIGHT_MS`（前端常量，非环境变量） | `src/api/frontend/app/src/views/permissions/useKeyAdmin.js` | `1800` | `<undecided>` | 编辑区临时高亮反馈时长缺少五源依据，需要产品/UX 时长要求或前端实测（含减弱动效与可访问性审阅）确认 |