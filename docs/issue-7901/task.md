# Issue #7901 Task Breakdown

1. 存储与迁移：DDL、表归属登记、迁移模块与 013 脚本、db_setup 注册。
2. 偏好判定层：`notify_pref.py`（一次查询两行、字段级合并、allow/layer、读写 facade）。
3. 三处闸门：`notify_user`、`enqueue_user_notify`、outbox 接力消费复判 + 终态标记。
4. API：全局/仓库覆盖 GET/PUT/DELETE，未传字段保持 NULL，OpenAPI 契约再生。
5. Web：`SettingsView.vue` 通知偏好区块 + zh/en i18n + cacheVer 抬档。
6. bot：`/notify` 指令族与中文别名、帮助文本、生效状态回显。
7. 测试与门禁：判定矩阵、无双入口回归、小规模测试矩阵，七项电池与契约/棘轮。
