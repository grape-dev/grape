# Issue #4361 方案设计

## 模块与职责

| 模块 | 职责 |
|------|------|
| `src/domains/runtime/engine/takeover.py` | 会话三字段读写、租约续期、代际分配与围栏、常量 `TAKEOVER_LEASE_TTL` |
| `src/domains/runtime/engine/sweep_takeover_lease.py` | 过期租约扫描回收：expired + 代际递增 + revoke + 事件回落 queued + 审计 + 重派；`takeover_lease_sweep_loop` |
| `src/domains/runtime/routes/events.py` | `redispatch_event_internal` 复用（不改） |
| `src/domains/runtime/migrations/takeover_lease_columns.py` | 三列补列 + 存量 active 会话租约回填 + post_check |
| `src/api/db_setup.py` | `register_migration(202611250001)` 登记 |
| `src/domains/runtime/schema_ddl.py` | 新装库 DDL 带列 |
| `src/domains/mgmt/routes/takeover.py` | status/progress/attach/renew 续租；finish/progress/request-finish 传 generation |
| `src/domains/runtime/public/__init__.py` | 门面转发 `renew_takeover_lease` / `assert_run_generation` |
| `src/api/server_tasks.py` | Event 进程启动租约 sweeper loop（main 单进程同函数调用） |

## 关键流程

1. **会话创建**：`generation = MAX(generation for repo_key+event_seq) + 1`（无则 1）；`lease_expires_at = min(now + TAKEOVER_LEASE_TTL(900s), token_expires_at)`；`last_heartbeat_at = now`。
2. **续租四路径**：
   - `GET /api/takeover/sessions/{id}`（status）读取后若 active → 刷新；
   - `GET ...?renew=1` → token 续期同时刷新租约（上限用新 token 过期）；
   - `POST .../progress` → 进展写入成功后刷新（心跳失败不阻断进展）；
   - `POST .../attach` → 记录本地会话时同事务刷新。
3. **代际围栏**：
   - `assert_run_generation(sess, generation)`：`generation` 缺省/<=0 → 放行（渐进兼容）；会话 `generation<=0`（存量）→ 放行；不匹配或会话代际小于同事件当前最大代际 → 409 `stale_run`（`extra` 带 request/curr/current_generation）；
   - 校验点在归属校验之后、任何事件/会话写入之前；finish 的幂等分支之前即可拦住被回收旧代。
4. **sweeper**：
   - 条件 UPDATE 抢占过期 active 会话：`status='expired', active_key=NULL, generation=generation+1`（`AND status='active'` 保证单飞；代际递增让旧 run 的迟到写入立即 stale_run）；
   - revoke takeover token；
   - 事件 `update_event_status(seq, "queued", result=reason)`；
   - 审计 `append_event(event_type="admin_action", action="takeover_lease_expired", payload 含 lease/heartbeat/generation/reason)`；
   - `redispatch_event_internal(seq, system_user)` 重派（其自带 redispatch/redispatch_failed 审计）；异常 → 事件收敛 failed + 原因，不留 queued 悬挂。
5. **循环**：`takeover_lease_sweep_loop()` 每 `GRAPE_TAKEOVER_LEASE_SWEEP_INTERVAL`（默认 60s）一轮，`_ReplicaLock("grape:sweeper:takeover_lease")` 跨副本单飞；`start_event_tasks` 控制开关，`stop_event_tasks` 取消。

## 一致性 / 失败语义

- 租约上限恒为 `token_expires_at`（token 失效即租约失效，不回退到超过 token 的窗口）。
- 回收前 60s grace（`GRAPE_TAKEOVER_LEASE_GRACE`），避免边界处心跳在途被误杀；15min 租约 + grace + 60s 扫描 < 20min 验收窗口。
- 所有回收写库为条件 UPDATE / 独立提交，幂等可重跑；会话已终态不会被二次处理。
- 审计/重派失败不阻断下一会话处理；重派失败把事件收敛 failed 并写原因（不静默悬挂）。
- DDL 失败抛错（不盖章，下次启动重试）；新旧库列定义逐字一致。