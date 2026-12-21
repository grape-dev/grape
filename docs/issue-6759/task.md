# Issue #6759 任务拆解

- [x] 新增 `grape_t_worker_instances` 迁移（202612160002，原取号 202612140002 与 dev 侧 #6670 撞号后重编）并登记表归属 runtime。
- [x] 新增 `engine/worker_instances.py`：实例键/登记/续租/过期清理/冲突描述。
- [x] 注册路由接入实例登记与冲突诊断，回包附 `instance_conflicts`；设备名冲突不静默覆盖。
- [x] 心跳路由接入实例租约续期。
- [x] RuntimeClient 注册/心跳附带实例身份并在本机日志打印冲突提示。
- [x] 新增 `GET /api/runtime/credentials/{cid}/worker-instances` 平台侧查询面并登记契约基线。
- [x] 端到端用例覆盖冲突、幂等、续租、过期、平台查询五种路径；查询面补 403/404/无 uid 三分支断言。
- [x] 台账结果接入 `/metrics`（registered/renewed/renew_missed/conflict/ledger_failed），租约默认值复用 `TAKEOVER_LEASE_TTL`。
- [x] 查询面补 `docs/openapi/14-runtime.md` 契约条目。
- [x] 回归：注册链路、迁移守卫、架构闸。
