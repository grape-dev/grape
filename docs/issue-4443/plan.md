# 方案设计：Issue #4443 排队空候选收敛

## 分层

```
业务入队（enqueue_task, service.py）
  └─ 入队后结构性空候选闸门 ──┐
                               ├─ queue_starve.probe_claim_candidates()  纯读，判 3 态：
龄期扫描（cleanup sweep_tasks_loop）│     no_tag_capability / no_scope_coverage / transient
  └─ queue_starve.sweep_queue_starved_once()
                               ├─ queue_starve.apply_structural_gate()  结构性空 → failed
                               └─ 软阈值 warn-once + 指标 / 硬阈值 cancelled
```

## 1. 候选探测（`probe_claim_candidates`）

与 `claim_by_tag` 同一把尺子（tag ∧ scope），三态判定：

1. `agent_runtimes` 0 行 → 注册表冷启动，`reason_code=""`（不判死，瞬态）；
2. `engine_capabilities`（`enabled=1 AND (tag=? OR tag='all')`）关联不到任何引擎 → `no_tag_capability`；
3. 有该 tag 的引擎，但无一条 scope 覆盖本任务 → `no_scope_coverage`。scope 口径与 `claim_by_tag` 对齐：
   `runtime_credentials.scope` 空/`global` 全覆盖；`repo` 要求 `owner_id` 去平台前缀后等于任务 `repo_key`
   （`from_repo_key`），`repo` 但 owner 为空 = 不覆盖；`user` 要求 `owner_name` 解析出的 uid == 任务 `user_id`。

探测只看「能力与归属」这一结构层，**不看** 在线/健康/满载——后者是瞬态，交给龄期扫描。

## 2. 派发前置闸门（`apply_structural_gate`）

- 触发条件：`runtime_id==0`（广播/池任务）且 `pool_tag`（或 `pool_agent_type`）非空；
- 动作：`UPDATE agent_tasks SET status='failed', exit_code=1, completed_at=?, result_text=?, errors=?, stream_ended=1 WHERE id=? AND status='queued'`；
- `result_text` 结构可检索：`repo_key=… pool_tag=… candidate_count=… waited_seconds=… reason_code=…` + 人话；
- 同事务回写关联事件终态（`service._cascade_event_terminal`，按任务终态映射：failed → failed，
  cancelled → cancelled），避免事件长挂 running。

## 3. 龄期扫描（`sweep_queue_starved_once`）

扫描 `status='queued' AND runtime_id=0`，按 `created_at` 计龄（默认扫描下限 120s，避开刚入队窗口）：

| 条件 | 动作 |
|---|---|
| 结构性空（再探测） | `failed` + 结构化原因（与闸门同款） |
| `age ≥ 3600s` | `cancelled` + 结构化原因 + 事件终态同步 |
| `age ≥ 1800s` 且未告警 | 一条 WARN + `grape_task_queue_starved_total{pool_tag,repo_key}` +1 + `errors` 落持久化标记 |

「只告警一次」：标记写在 `agent_tasks.errors`（`queue_starved_warn_at=<iso>`），跨扫描周期/进程重启仍生效，
任务结束后随行自然消失——不新增列、不做 DDL。

接线：`cleanup.sweep_tasks_loop()`（900s 周期，C 维度）与 `sweep_tasks_once()` 中各调用一次，
统一用 `cleanup._sweep_cursor()`（own-DSN 独立连接 / 单库 `db_lock` 两态），不新增抢锁面。

## 4. 场景校验（`_validate_scene_pool_capability`）

保存场景时对「广播模式节点」（无 `engine_runtime_ids`/`uids`/`engine_selector`）逐角色检查
`engine_capabilities` 是否存在 `enabled=1 AND (tag=角色 OR tag='all')`：

- 新建场景命中缺失 → `400`（提示补齐引擎能力或调整节点）；
- 更新存量场景 → `log.warning` 不阻断；
- `agent_runtimes` 为空（冷启动/测试）→ 跳过，避免空环境误阻断。

显式绑定模式的节点由既有 `_validate_scene_engine_ids`（存在性/scope/能力）负责，这里不重复。

## 5. QA 复审修订（PR #2304）

| Required | 修订 |
|---|---|
| 提交错连 | `converge_queued_task` / `mark_warned` / `apply_structural_gate` 增加 `commit` 回调；enqueue 传 `_rt_db.commit`，sweeper 传 `cleanup._commit`（own 模式无操作），缺省提交游标自身连接。 |
| 事件状态 | 按 `final_status` 调 `_cascade_event_terminal`（cancelled → 事件 cancelled），不再固定 `_sync_event_failed`。 |
| 三库拓扑 | 场景校验经 `runtime.public.pool_capability_snapshot()` 走 runtime 域连接，禁止 mgmt 主库直查。 |
| 能力空表瞬态 | 快照返回 enabled 能力行数；为 0 时跳过校验（与探测口径一致），不误 400。 |
| 测试隔离 | `sweep_queue_starved_once(task_ids=...)` 只扫用例自建任务；共享库滞留行不参与断言。 |

附带的低风险项：`errors` 诊断先按条/note 截断再序列化（保持 JSON 可解析）；龄期扫描路由标签
与入队闸门一致（`pool_tag` 优先、退 `pool_agent_type`）。

## 影响面

| 文件 | 类型 |
|---|---|
| `src/domains/runtime/engine/queue_starve.py` | 新增 |
| `src/domains/runtime/engine/service.py` | `enqueue_task` 接入闸门 |
| `src/domains/runtime/engine/cleanup.py` | 龄期扫描接线（loop + once） |
| `src/domains/insight/observability/__init__.py` | 指标 Counter + 埋点函数 |
| `src/domains/mgmt/routes/scenes.py` | 场景能力校验分级 |
| `tests/runtime/test_issue_4443_queue_starved.py` | 新增单测 |
| `tests/mgmt/test_issue_4443_scene_capability.py` | 新增单测 |

## 兼容与回退

- 全部新增逻辑可 env 关闭：`QUEUE_STARVED_GATE=0`（闸门）、`QUEUE_STARVED_SWEEP=0`（龄期扫描）；
- 阈值可调：`QUEUE_STARVED_WARN_SECONDS`（1800）/ `QUEUE_STARVED_CANCEL_SECONDS`（3600）/ `QUEUE_STARVED_MIN_AGE_SECONDS`（120）；
- 无 DDL、无状态机新增状态（复用既有 `failed` / `cancelled`），老库直接可用。