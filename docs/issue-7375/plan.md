# Plan: Issue #7375 实现方案

## 架构

在既有 401 拒绝链路上三点增强，全部 best-effort、绝不改变 401 语义：

```
revoke(console, mgmt/settings) ──写──▶ insight 墓碑表(新)
                                          ▲ 查/反查
401 not_found(runtime routes) ──diag=revoked_deleted + credential_signal──▶ worker(client/cloud/pull)
        │                                          │ 识别信号
        └─ burst 双层抑制（内存 (ip,hash8) 窗口 + 墓碑 last_burst_alarm_at 24h CAS）
                                                   ▼
                                        立即 retire（不等 5 轮）
```

## 新表（insight 域，不 ALTER 热表）

`grape_t_obs_runtime_credential_tombstones`：

| 列 | 类型 | 说明 |
|---|---|---|
| id | VARCHAR(32) PK | 写入方生成 UUID（A12 口径） |
| credential_id | INTEGER | 被吊销凭据 id |
| token_hash | TEXT UNIQUE | sha256(token) 全量 hex（401 路径已有 h，精确反查） |
| token_fp | TEXT | `sha256:<12>`（台账口径，可由 token_hash 前 12 位派生） |
| name / device_name / owner_name | TEXT | 吊销时快照（行删除后反查带出） |
| org_id / scope / owner_id / repo_key | TEXT | 吊销时的租户可见性快照（待办按当前身份收窄） |
| revoked_at | TEXT | ISO(UTC) |
| last_burst_alarm_at | TEXT | 跨 master 24h 聚合抑制时间戳（原子 CAS） |

写入走 revoke 主链路：删行前取快照、删行提交后同步单行 upsert（登录态低频动作，失败仅告警）；
查询走锁外只读连接（复用 `_credential_row_by_hash` 模式）；24h 抑制用单条 UPDATE 比较并交换
（rowcount 判胜负），多 master 并发只有单赢家。

## 模块改动

| # | 模块 | 改动 |
|---|---|---|
| 1 | insight/observability/runtime_credential_tombstones.py（新） | write_tombstone / lookup_tombstone / burst_alarm_accept / reissue_todos + ensure/verify_table / ensure/verify_scope_columns（迁移用） |
| 2 | insight/schema_ddl.py | 新增 `_OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL` |
| 3 | insight/public/__init__.py | 导出 write_tombstone / lookup_tombstone / burst_alarm_accept / runtime_credential_reissue_todos（函数内 import，转发不改语义） |
| 4 | api/db_setup.py | `_NEW_TABLES` 注册 + 注册式迁移 202612170003（建表）/ 202612180001（存量库补租户快照列） |
| 5 | configs/table_ownership.json | 登记 `grape_t_obs_runtime_credential_tombstones: insight` |
| 6 | runtime/routes/runtime.py | `_credential_reject_diag(row, tombstone)` 墓碑分支；`_reject_credential` 一次性墓碑查询（row=None 时）+ detail 增嵌 `credential_signal`（code/message 不变）；`_record_credential_rejection` 补归因字段 + 第二层 24h 持久抑制（仅 diag=revoked_deleted 生效） |
| 7 | runtime/public/__init__.py | 新具名查询 `runtime_credential_revoke_fields`（token_hash/name/device_name/owner_name/org_id/scope/owner_id/repo_key by id，吊销前捕获）+ `runtime_credential_revoke_snapshot` 快照封装 |
| 8 | mgmt/routes/settings.py + mgmt/routes/install.py | 删行前取墓碑快照、删行提交后 best-effort 写入（revoke 主链路与 delete_install_host 同一口径）；`/agent-runtimes` 的 `needs_reissue` 按当前 org/scope/owner/repo 可见性收窄 |
| 9 | runtime/engine/client.py | `CredentialRevokedError` 携带 revoked_deleted/credential_id（解析 401 body 的 credential_signal）；401 raise 点透传响应文本 |
| 10 | runtime/engine/pull_worker.py / cloud_worker.py | 401 streak 判定前先看 revoked_deleted → 立即 retire（不等 5 轮） |
| 11 | frontend RuntimesView.vue + locales | Worker 候选区顶部「需重新签发」待办卡片（needs_reissue 非空时显示） |

## 关键决策

- **detail 增嵌不覆盖**：`credential_signal` 作为新键加入 detail，`code:401` 与 message 原样保留
  —— 红线「401 语义不变」与既有消费方（test_3751 断言 message）零破坏；worker 解析失败/无键
  时行为与旧版完全一致（向后兼容）。
- **第二层抑制仅对墓碑命中 hash 生效**：未认证请求无法凭空造出墓碑行（revoke 由登录态触发），
  键空间天然有界，公网 token 洪泛不能借抑制键放大表写入。
- **抑制时间戳为 DB 行内 CAS**：单条 UPDATE `WHERE token_hash=? AND (last_burst_alarm_at='' OR
  last_burst_alarm_at<?)`，rowcount=1 才出声——多 master 并发只有单赢家，时钟偏差不影响单赢家语义。
- **agent.py 不改**：register 路径收到 CredentialRevokedError 本就立即落终态上抛（#3878），
  `revoked_deleted` 信号经 client 透传后语义自动收紧，无需单独处理。

## 测试 seam（公开接口层）

- insight public 四函数（跨域调用方真正走的面）；
- HTTP 层：FastAPI TestClient POST /api/runtime/register 401 → 日志/diag/detail（复用 #3878 套路）；
- worker 层：`CredentialRevokedError` 构造解析 + 立即 retire 判定函数；
- 抑制跨 master：两个独立 sqlite 连接写读同一墓碑行验证 CAS 单赢家。
