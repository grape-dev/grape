# Spec：Issue #4375 auto-advance 回滚读 events 落到 mgmt 库恒 1146

> 来源：Issue #4375 正文 + Issue Agent 发布的 Spec（评论 203746546）。本文件为实现侧对齐版，
> 补齐落地后的代码位置与验证口径。

## Objective

恢复「auto-advance 下游事件失败 → `issue.stage` 由 `guard.to` 退回 `guard.from`」守卫，使其在
mgmt / runtime / insight 分库拓扑下真正执行。

该守卫在 mgmt 进程 100% 失败（异常被 `except` 吞成 WARNING），下游失败后 stage 停在从未运行的
节点：看板显示「已进入但没跑过」的阶段，断链只能人工 re-dispatch。

## 现状（改动前）

- `src/domains/runtime/pipeline/event_pipeline.py::_rollback_auto_advance_stage`（本分支 4335 行）
  用 `src.kernel.session_manager.db` 直查 `events`。`events` 归 runtime 域
  （`grape_prod_runtime.events`），mgmt 进程该通道解析到 mgmt 库 → 恒
  `(1146, "Table 'grape_prod_mgmt.events' doesn't exist")`。
- 异常分支 `log.warning(...)` 后 `return`，回滚动作永不执行（生产 `grape-mgmt` 约 5 条/小时）。
- 同源残留口子：`src/domains/runtime/public/__init__.py::_any_cursor` 自带第二套判定
  「`uses_own_dsn("runtime") ? 域连接 : 进程主库`」，三库拓扑缺 `GRAPE_DSN_RUNTIME` 时静默回落
  进程主库。`skill` 表读取（`src/api/skill_display.py` 的展示名解析链）经它打到 mgmt 库，
  约 8 条/小时 `Table 'grape_prod_mgmt.skill' doesn't exist` 并降级 display_name。

## Scope

### In

1. `src/domains/runtime/public/__init__.py`
   - 新增具名查询 `event_routing_payload`：`SELECT repo_key, issue_id, payload FROM events WHERE seq=? LIMIT 1`，
     以 `event_routing_payload(seq)` 公开（返回 `{repo_key, issue_id, payload}`；无行/非法 payload → `None`）。
   - `_any_cursor` 收口到 `db_registry.cursor_for("runtime")`：`domain` → 域连接，`local`
     （单库 / 本域进程）→ 进程主库，三库缺 DSN → 显式 `DomainUnavailable`，**绝不回落**进程主库。
2. `src/domains/runtime/pipeline/event_pipeline.py`
   - `_rollback_auto_advance_stage` 删掉 `session_manager.db/db_lock` 直查，改调 runtime 域 public 只读口；
     短路语义（seq 非法 / 无行 / payload 非 dict / 无 `stage_guard` / `from==to` / 当前 stage ≠ `guard.to`）不变。
   - 失败日志 WARNING → ERROR，携带 `seq`、`stage_guard` 影响的 issue 号、
     `db_registry.conn_facts("runtime")`（`route / target_db / pid / host`，脱敏）。
3. `src/api/skill_display.py`：已走 `runtime_public`，随游标原语修复生效，回归确认不再降级。

### Out

- 不回填历史已卡住的 `issue.stage`（另立巡检回填单）。
- 不改 `events` / `skill` 表域归属与 DDL，不做数据迁移。
- 不新增 Loki 告警规则，不改展示名回退优先级语义。

## Acceptance Criteria（对应测试）

| AC | 覆盖用例 |
|----|---------|
| 双库拓扑下回滚不出现 1146，stage 由 `guard.to` 回退 `guard.from` | `test_dual_db_rollback_reads_runtime_domain_and_restores_stage`、`test_dual_db_rollback_does_not_touch_process_db` |
| 下游终态 failed 用例断言 `issue.stage` 已回退 | `test_failed_downstream_event_rolls_back_issue_stage` |
| 四类短路（无 stage_guard / stage 已变 / payload 非法 / seq 非法）不回退不抛异常 | `test_bad_payload_short_circuits`、`test_stage_already_moved_short_circuits`、`test_invalid_seq_short_circuits`、`test_missing_event_row_short_circuits`、`test_equal_from_to_short_circuits` |
| `resolve_skill_display_name` 双库返回 display_name 且不降级 | `test_resolve_skill_display_name_reads_runtime_domain_in_dual_db` |
| 缺 DSN 显式 `DomainUnavailable` / ERROR 带 conn_facts，不回落 mgmt | `test_missing_runtime_dsn_raises_domain_unavailable`、`test_rollback_failure_logs_error_with_conn_facts` |
| 现有测试全通过 | `pytest tests/api tests/runtime`（其余全绿；`tests/api/test_a2a_response_contract.py` 两例为基线既有红） |

## 上线前置（Deploy Prerequisites）

> 回滚守卫**只在下列条件满足时真正生效**；否则仍是 `route=unavailable` 的 ERROR，
> `issue.stage` 不会回退（AC 不达成）。这是本单的部署边界，不是代码可再兜底的场景。

1. **mgmt / insight 主机必须配置可连的 `GRAPE_DSN_RUNTIME`**（指向 `grape_prod_runtime`，
   账号具备 `events` / `skill` 读权限）。`_any_cursor` 已收口到
   `db_registry.cursor_for("runtime")`：
   - `route=domain`：三库拓扑且 DSN 在 → 读/写 runtime 库（本单目标形态）；
   - `route=local`：单库拓扑或 runtime 本域进程 → 进程主库（不需要该 DSN）；
   - 三库拓扑缺 DSN / 连不上 → 显式 `DomainUnavailable`，**绝不回落 mgmt 主库**。
2. **发布顺序**：先确认 runtime 库可达（`SELECT 1`），再滚动 mgmt / insight；每台主机上线后用
   `db_registry.conn_facts("runtime")` 核对 `route=domain`、`target_db=grape_prod_runtime`，
   再放量。未做连通性探测就发布，会让「显式失败」在页面上表现为若干读接口 5xx（见影响面）。
3. **观察项**：runtime 本域进程（`route=local`）的 `_any_cursor` 现在是「进程主库 + 全局
   `db_lock`」，上线后观察 `db_lock` 等锁 / 慢持有指标（`db_lock slow hold`、等锁封顶 503），
   确认后台扫描与前台请求没有串到同一把锁上。
4. **数据面**：历史已卡住的 `issue.stage` 不回填（Out of Scope），上线后仍可能看到旧数据；
   只有新发生的失败事件才会回退。首小时以 ERROR 计数归零作为验收，不以存量数据作为判据。

## 影响面与降级验证（Blast Radius / Degrade）

`_any_cursor` 是 runtime public 全部具名查询原语的共用通道（`read_one_any` /
`read_all_any` / `exec_any` / `_any_tx` 及直接调用方），一个定义、约 220 个 public 函数经它
取连接。语义变化只有一处：**三库拓扑缺 `GRAPE_DSN_RUNTIME` 时，从「静默回落进程主库
（打错库 / 1146 / 空结果）」改为「显式抛 `DomainUnavailable`」**。因此：

- 有既有降级分支的调用方（多数 mgmt / insight 读接口 `try/except` 后返回 `None` / 空列表 /
  回退 display_name）行为与之前一致，只是日志里从 1146 变成 `DomainUnavailable`；
- 没有降级分支、又未做 DSN 连通性保障的接口，会在缺 DSN 时直接 5xx —— 这是「上线前置」
  第 1/2 条要拦截的形态，不是本单要兼容的形态。

受影响端点（机械检索：`rg -n "_any_cursor" src/domains/runtime/public/__init__.py`，再按
`runtime_public.<func>` 反向查 mgmt / insight 路由；下表按路由模块归组）：

| 域 / 模块 | 代表端点 | 通道（runtime public） |
|-----------|---------|------------------------|
| scenes | `GET /api/scenes/with-pipeline`、`/market*`、`/{id}/engine-status`、`/skills/{agent_type}` | `skill_*` / `runtime_*` / `scene_skill_search` |
| settings | `GET/POST/PUT /api/settings/agent-runtimes*`、`/runtime-credentials*`、`/agent-runtimes/{id}/tags`、`/event-action-filters*` | `runtime_*` / `list_*_credentials` / `role_caps_inventory` |
| skills | `GET /api/skills/*`（search / stats / by-id / download / related） | `skill_search` / `skill_agent_counts` / `skill_download_row` |
| autopilot | `GET /api/autopilot/executions*`、`/tasks*` | `list_autopilot_executions` / `runtime_ids_by_engine_uids` |
| feedback | `GET /api/feedback/context/{event_seq}`、`/feedback/list`、`/feedback/stats` | `read_one_any` / `get_meta_value_any` |
| devstage | `GET/PUT /api/devstage/config`、`/templates`、`/specs`、`/environments*` | `credential_health_rows_any` |
| agents | `GET /api/agents/types`、`GET /api/agents/{name}/{owner}/{repo}` | `events_search` / `agent_session_row` |
| repos / git-repo | `GET /api/repos/*`、`/api/git-repo/*`（takeover 会话态） | `takeover_session_status_any` |
| 健康检查 | `GET /health`、`/healthz`、`/readyz`、`/health/realtime`、`/metrics` | `health_*` |
| skill 展示名 | scenes / dashboard 列表 enrich（`src/api/skill_display.py`） | `skill_display_*_any` |
| 能效看板（insight） | `GET /api/dashboard/efficiency*` | `efficiency_*`（仍走 `_owner_cursor`，见遗留项） |

> 上表是「受 `_any_cursor` 语义变化影响的入口面」，不等于全部都会失败——有降级分支的按既有
> 语义降级。发布前置的连通性探测是保证这些入口在缺 DSN 时不出现 5xx 的唯一手段。

### 降级验证

- 单测：`test_missing_runtime_dsn_raises_domain_unavailable`（缺 DSN 显式失败，不回落 mgmt 哨兵）、
  `test_rollback_failure_logs_error_with_conn_facts`（ERROR 带 `route=unavailable/target_db/pid/host`）、
  `test_resolve_skill_display_name_reads_runtime_domain_in_dual_db`（展示名读 runtime、不降级）、
  `test_dual_db_rollback_does_not_touch_process_db`（进程库为哨兵，触达即红）。
- 拓扑 fixture：4 个既有用例补钉 `db_registry.route_of`（`test_issue_3763_autopilot_exec_domain`、
  `test_runtime_write_primitive`、`test_3738_meta_upsert_idempotent`、`test_s126_credential_usage_log`），
  防止「只 patch `uses_own_dsn` 就以为走了域连接」的假绿。
- CI：`.github/workflows/lint.yml` 新增 step
  `Auto-advance rollback / runtime domain routing regression (issue #4375)`，纳入 20 例新增回归 +
  上述拓扑用例（39 passed），PR 上可直接复算。

### 遗留（另立单 Issue #4377）

`src/domains/runtime/public/__init__.py` 仍有 4 处 `uses_own_dsn("runtime")` 判定未随迁：
`:45 available()`、`:885 purge_user_rows()`、`:3504 _owner_cursor()`（读路径，`efficiency_*`
走它）、`:5003 _any_tx()`。三库缺 DSN 时 `_owner_cursor(cursor)` 仍会复用调用方（insight 库）
游标 → `/api/dashboard/efficiency*` 的 1146 残留。本单不扩范围，已登记 Issue #4377 跟进。

## 成功判据（上线后）

- 1 小时内 `Pipeline: auto-advance stage rollback failed` 与
  `resolve_skill_display_name failed ... doesn't exist` 计数归零；
- 若仍出现，ERROR 行的 `route=domain` 说明打到 runtime 库（问题在数据），`route=unavailable`
  说明该主机缺 `GRAPE_DSN_RUNTIME`（配置问题，回到「上线前置」逐项核对），可与「旧进程未
  重启」区分；`route=unavailable` 时本 AC 不达成。