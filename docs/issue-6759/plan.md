# Issue #6759 方案设计

## 根因

注册链路把「凭据」当成唯一身份：同一凭据下每个 Worker 进程的注册都 upsert 同一
`agent_runtimes` 行并覆写 `runtime_credentials.device_name`。链路没有记录「当前有哪些
进程在用这个凭据」，因此无法在第二个实例出现时给出冲突诊断。

## 设计

1. 新增 runtime 域表 `grape_t_worker_instances`：每行一个注册实例，主键
   `(credential_uid, instance_key)`（跨表引用用凭据稳定键 uid，不用会随表重建失效的
   行 id），记录 device_name / host_name / workdir / pid / first_seen_at /
   last_seen_at / lease_expires_at。
2. `engine/worker_instances.py` 负责实例键派生、登记/续租、过期清理与冲突描述：
   - 实例键优先用 Worker 上报的 `instance_id`；否则用 host + 工作目录（改名不影响
     键稳定性），最后回退设备名；
   - 注册登记并续租，心跳续租；租约过期（默认取运行时域既有 `TAKEOVER_LEASE_TTL`
     即 900s，`RUNTIME_WORKER_INSTANCE_LEASE_TTL` 以正整数秒覆盖）的实例被清理，
     不再计入活跃实例。
3. 注册路由：
   - 记录本次实例并检测同凭据下其它活跃实例；
   - 冲突时服务端输出 `worker_identity_conflict` 结构化日志，并在注册回包附
     `instance_conflicts`（含各实例设备/主机/工作目录/pid 与处置建议）；
   - 既有设备名与本次不同且存在冲突时保留既有设备名，记录
     `worker_device_name_conflict`，不静默切换执行环境；单实例改名仍照常更新。
4. 客户端：注册/心跳自动附带实例身份；收到冲突回包时在本机日志打印冲突提示。
5. 迁移：`202612160002 issue6759-worker-instances-table`（注册式建表，幂等，带
   post_check）；表归属登记 runtime 域。原取号 202612140002 与 dev 侧 #6670
   `issue6670-agent-tasks-recovery-attempts` 撞号，rebase 到 dev 后重编为
   202612160002（同一 version 两条异名迁移会让台账判「已执行」而永久跳过）。
6. 平台侧查询面 `GET /api/runtime/credentials/{cid}/worker-instances`：按凭据返回
   仍持租约的实例列表（设备/主机/工作目录/pid/租约），运维与派发无需翻日志；仅
   服务控制台/派发 HTTP 消费，不纳入 grape CLI 开放能力，契约文档见
   `docs/openapi/14-runtime.md`。
7. 观测：台账登记/续租与冲突同 `binding_health.py` 的 registry 锚点范式计数
   `grape_runtime_worker_instances_total{outcome=registered|renewed|renew_missed|conflict|ledger_failed}`，
   使迁移未生效或 SQL 方言不符导致的台账失效在 `/metrics` 可见，而非只剩一行日志。

## 兼容与降级

- 旧 worker 不传实例字段：回退设备名作实例键，行为不回归。
- 台账缺表（滚动升级窗口）：登记异常被捕获并告警，注册主链路不阻断。
- 注册幂等：同一实例重复注册只刷新租约，不新增引擎行/实例行。

## 测试

- HTTP 端到端：第二实例注册返回冲突（含两台设备名/工作目录与处置建议），设备名保留
  首个；重复注册幂等；心跳续租；过期实例不计冲突。
- 现有注册/迁移/协议用例回归。
