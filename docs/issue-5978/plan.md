# Issue #5978 — 实现方案

## 改动清单

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/schema_ddl.py` | `agent_tasks` 新增 `pool_explicit INTEGER DEFAULT 0` |
| `src/domains/runtime/migrations/pool_explicit_column.py` | 存量库补列迁移（202612040002，属主域守卫 + post_check） |
| `src/api/db_setup.py` | `register_migration` 字面量登记 202612040002 |
| `src/domains/runtime/engine/engine_select.py` | 新增 `resolve_pool_explicit`（显式集合标记单点推导） |
| `src/domains/runtime/engine/service.py` | `enqueue_task` 落 `pool_explicit`；`claim` / `claim_by_tag` 广播关闭分支放行显式集合；判死文案按显式集合分流 |
| `src/domains/runtime/pipeline/event_pipeline.py` | `_scene_pool_gate` 产出 `pool_explicit`；`_enqueue_pipeline_task` 透传并派生；direct/failed 快照列全覆盖 |
| `src/api/a2a_dispatch.py` / `src/api/pipeline_executor.py` | 门禁显式标记透传到入队 |
| `src/domains/runtime/pr_merged_sre_retry.py` | SRE 重试入队沿用显式标记 |
| `src/domains/runtime/routes/events.py` | 重派 `_build_enqueue_kwargs` 沿用/重建显式标记 |
| `src/domains/runtime/routes/chat.py` | Chat 指定引擎标记 `pool_explicit=1`（仍走定向 runtime_id） |
| `src/domains/runtime/engine/scheduler.py` | 自动化远端入队：任务级 `engine_runtime_ids/uids` 绑定随池落 `pool_explicit=1` + `pool_engine_source=directed`（空集合不置显式） |
| `tests/runtime/test_issue_5978_pool_explicit.py` | 新增 20 条用例（标记推导 / 来源优先 / claim / claim_by_tag / 空集合与 NULL 集合反例 / 入队落库 / 重派 / 判死文案 / 自动化任务派发） |

## 关键决策

1. **不靠 `pool_engine_ids` 非空猜测显式**：标签广播/自动选择也可能非空；用独立列
   记录来源语义，避免误放行破坏 #5326。
2. **保留池调度形态**：`pick_engine` 仍返回 0，`pool_engine_ids` 仍是集合；只是加标记，
   不把多实例退化为硬绑定。
3. **列缺失兼容**：未迁移旧库 `_table_columns` 检测不到 `pool_explicit` 时，
   `claim` / `claim_by_tag` 回落 #5326 原语义（关闭广播整段跳过池任务），不抛错。
4. **`claim` 与 `claim_by_tag` 同一把尺子**：两处都按 `pool_explicit=1` 放行，
   锁内仍执行 `pool_engine_ids` 名单 + selector + 角色守卫，圈池语义不变。

## 风险

- 显式标记漏置 → 任务在关闭广播引擎上仍不可调度（回到缺陷形态）。已覆盖全部入队入口
  （pipeline / a2a / pipeline_executor / pr_merged retry / redispatch / chat / 自动化任务）并有测试。
- 反例：纯广播任务被误认领 → 关闭广播引擎仍只认领 explicit=1，测试覆盖。

## 复审整改（QA PR #2986 一轮，F1~F5；二轮 F6）

| 编号 | 整改 | 位置 |
|------|------|------|
| F1 | 显式分支追加「集合非空」前置：`AND COALESCE(pool_engine_ids,'') != ''`（claim / claim_by_tag 同款）。空集合的「显式」= 无约束广播，回落 #5326 现状 | `service.py` 认领准入 |
| F4 | `resolve_pool_explicit` 改来源优先：显式来源 → 1；非显式来源（`auto`/`scene_missing`/selector）→ 0 **早退**，不再被 `scene_id` 兜底改判 | `engine_select.py` 单点推导 |
| F2 | 新增套件注册进 lint CI（与 #5326 步骤相邻） | `.github/workflows/lint.yml` |
| F3 | PR body 回填实跑命令与真实收集数 | PR #2986 |
| F5 | 智能推荐完成 → VOD 重派入口补传 `scene_id` + 门禁产出的 `pool_explicit`（该入口 evt 无场景上下文，只传池会被 `_resolve_pool_engine_source` 推成 `auto` → 标记回落 0 → 落成广播形态）；`selector` 分支不表态（`None`）交入队侧推导，避免把 `directed` 定向集合压成广播 | `event_pipeline._redispatch_vod_after_recommend` |
| F6 | 自动化远端入队补落显式标记：`_execute_autopilot_remote` 探测到任务级 `engine_runtime_ids/uids` 健康绑定（池非空）时传 `pool_explicit=1` + `pool_engine_source=directed`；无绑定仍是纯广播（0）。否则 `enqueue_task` 按「无来源」推导为 0，`broadcast_enabled=0` 的引擎在 `claim`/`claim_by_tag` 显式分支认领不到，自动化任务恒 queued 直至判死（D06 第 6 面） | `scheduler.py` 自动化入队 |

F1 遗留业务口径（交人工裁决，不在本次代码内拍板）：`a2a_dispatch` 定向远端入队只落
`pool_explicit` 不落 `pool_engine_ids`，该任务被 dispatched 超时回收后成为「显式但无集合」，
现按拒绝认领处理（fail-closed，与 #5326 一致）；若业务要求回收后回到池内竞争，应在派发侧
补落集合（定向即 `[engine_id]`），需评估进入 `_check_stale_queued_tasks` 收敛面的影响。