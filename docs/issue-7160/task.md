# Issue #7160 任务拆解

1. 新增测试 `tests/insight/test_issue_7160_gap_notify_lifecycle.py`（先红）：种子策略字段与存量回填、gap 事件进通知/升级候选、静默 >24h 设备离线待确认收敛不重开、心跳恢复回落 active、7 天退役、revoked 不迁移。
2. runtime 迁移与 schema：`runtime_credentials_device_state.py` 注册 `202612240007`，`db_setup` 登记，`schema_ddl` 建表带列。
3. runtime 公共原语：gap/静默行带 `device_state`；`mark_silent_devices`；心跳恢复 `active` 接线。
4. insight gap：返回事件、设备状态 gate、open 缓存同步。
5. insight alerts：种子通知/升级默认值与存量回填；`evaluate_rules` 合并 gap 事件并做策略扫描。
6. main 循环：低频状态迁移调用与失败留痕。
7. 全量回归 `tests/insight/test_obs_gap.py`、`tests/insight/test_obs_alerts.py`、新增用例与迁移注册守卫。