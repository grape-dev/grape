[Coding Agent] Issue #4361 Spec（源自 Issue 评论 Spec Document，开发基线 weekly-mys）

## 一、可开发性评级：ready

四维结论：需求完整（三条期望 + 四条验收明确）；技术可行（`takeover.py` 已有会话模型/懒清理，`cleanup.py` 有 sweeper 范式，`routes/events.py::redispatch_event_internal` 提供内部重派通道）；依赖就绪（无新增外部依赖，DDL 走 `register_migration` 注册式迁移）；范围确定（服务端契约先行，kit 侧心跳/409 处理同批另交付）。

## 二、Spec：Issue #4361 — takeover lease + run generation fencing

### Objective
为 takeover 会话引入租约（`lease_expires_at` / `last_heartbeat_at` / `generation`）与代际围栏：本地 agent 断网/挂掉后由 sweeper 自动回收并重派；旧 LocalRun 的迟到写回被代际围栏 409 拒绝，杜绝「接管中」悬挂与旧 run 覆盖新 run。

### Scope
**In Scope**
- takeover session 三字段 + DDL 迁移（存量空值兼容）。
- progress / status / renew / attach 四路径续租：默认 15min 滚动续租，上限为 token TTL。
- finish / progress（及 request-finish）携带 `generation`，服务端校验代际；旧代返回 409 `stale_run`，不覆盖事件。
- sweeper 周期扫描：租约过期 → session expired（代际递增）→ 事件回落 queued → 复用 redispatch 内部通道重派当前节点。
- 回收 / 重派各留审计事件（含原因、租约与代际快照）。

**Out of Scope**
- kit 侧心跳与 409 处理（同批 kit issue 另行跟进）。
- #4358 / #4359 / #4360 同批并列内容。

### Technical Approach
1. `src/domains/runtime/engine/takeover.py`：会话创建写入 `generation`（同 event_seq 单调递增）、`lease_expires_at`（min(now+15min, token_expires_at)）、`last_heartbeat_at`；新增 `renew_takeover_lease()` 与 `assert_run_generation()`。
2. finish / progress / request-finish 在归属校验后先过代际围栏（未携带 generation 时渐进不围栏；存量会话 generation=0 亦不围栏）。
3. sweeper：新增 `engine/sweep_takeover_lease.py`，复用 `cleanup._sweep_cursor` / `_ReplicaLock` 范式，独立 60s 循环（租约 15min → 断网 ~16min 内回收，满足 20min 验收）。
4. 回收：条件 UPDATE 抢占（`status='active'` 守卫）→ 代际递增（旧代迟到写入即 stale_run）→ revoke token → 事件回落 queued → 审计 → `redispatch_event_internal` 重派；重派失败把事件收敛 failed 并留因，不留悬挂。
5. 迁移：新增 `src/domains/runtime/migrations/takeover_lease_columns.py`，`db_setup.register_migration` 登记（domains=("runtime",)、kind=safe、post_check 列存在性）；新装库由 `schema_ddl._TAKEOVER_SESSIONS_DDL` 直接带列。

### 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 租约时长 | 固定 TTL / 滚续 | 15min 滚续，上限 token TTL | 平衡失联检测灵敏度与误杀风险 |
| 代际归属 | 独立计数器 / 会话字段取同 event 最大值 | 会话字段 + 同 event_seq MAX | 无新增表；重派/新会话天然递增 |
| 过期后处置 | 直接失败 / 回落重派 | session expired + 事件回落 queued + redispatch | 节点失联属常见场景，自动重派保证不悬挂 |
| 旧代拒收 | 静默丢弃 / 显式 409 | 409 `stale_run` | kit 可感知并停止写回，契约明确 |
| 兼容性 | 强制 generation / 渐进 | 未携带 generation 暂不围栏 | 避免老 kit 立即中断 |

### Affected Modules
| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/domains/runtime/engine/takeover.py` | 修改 | 三字段 + 续租 + 代际校验 |
| `src/domains/runtime/engine/sweep_takeover_lease.py` | 新增 | 过期回收 → 回落 → 重派 + 审计 |
| `src/domains/runtime/routes/events.py` | 复用 | `redispatch_event_internal` 内部重派通道 |
| `src/domains/runtime/migrations/takeover_lease_columns.py` | 新增 | 三字段 DDL + 存量回填 |
| `src/api/db_setup.py` / `schema_ddl.py` | 修改 | 迁移登记 / 新装库 DDL |
| `src/domains/mgmt/routes/takeover.py` | 修改 | 四路径续租 + generation 透传 |
| `src/api/server_tasks.py` | 修改 | 启动独立租约 sweeper loop |
| `tests/` | 新增 | 续租刷新 / 旧代 409 / sweeper 回收回落 / 审计落盘 |

### Acceptance Criteria
- [ ] 断网 20min：节点自动回落重派，无「接管中」悬挂。
- [ ] 旧 run 在新 run 开始后 finish：返回 409 `stale_run`，不覆盖事件。
- [ ] 正常续租（progress/status/renew/attach 任一路径心跳）不被 sweeper 误杀。
- [ ] 过期回收 / 重派有审计事件，可查原因。
- [ ] 所有现有测试通过。
- [ ] 新增测试覆盖：续租刷新、旧代 409、sweeper 回收回落、审计落盘。

### Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| sweeper 误杀正常续租会话 | High | 15min ≫ 心跳间隔 + 回收前 60s grace + 专项测试 |
| 并发回收与续租竞态 | Med | 条件 UPDATE（status='active' 守卫）+ 代际递增；过期后写入 409 |
| 老 kit 无 generation 导致回归 | Med | 未携带 / 存量会话 generation=0 时不围栏，同批 kit issue 收口 |
| DDL 迁移影响存量会话 | Low | 空值兼容 + 懒清理语义保持 |