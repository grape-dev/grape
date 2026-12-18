# Task: Issue #6809

- [ ] T1 kernel 采样 sink（watchdog_scan 产结构化采样，sink 可注入，异常绝不外抛）
- [ ] T2 insight 窗口桶累加 + flush + `lock_hold_windows` / `http_5xx_windows` 读接口
- [ ] T3 DDL + 迁移（grape_t_obs_incident_windows / grape_t_obs_incident_issues，双后端）
- [ ] T4 联合判定 + 去重键 + 台账（alert_policy 纯函数 + alerts 联合段）
- [ ] T5 6h 兜底扫描 + 每轮自证统计
- [ ] T6 路由 `GET /api/obs/lock-hold`
- [ ] T7 测试：事故回放 1 告警 1 建单、二次回放只累计、单条件不触发、p95/p99 回归、兜底建单/跳过
- [ ] T8 全量测试 + 自审查 + PR（base=dev-liufei）
