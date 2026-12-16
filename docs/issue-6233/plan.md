# Issue #6233 — 方案设计

## 技能选择优先级

新增纯函数层 `src/domains/runtime/engine/a2a_skill_selection.py`：

1. 显式字段（`payload.skill_id` / `target_skill_id` / `skill` / `skill_name` /
   `target_skill`）→ `origin=explicit`，最可靠；
2. `context` 文本显式命名的已注册技能 → `origin=context_named`，**分层逐档选取**。
   该档默认关闭（`GRAPE_A2A_CONTEXT_NAMED_SKILL=1` 才生效）：Issue #887 复盘中，正文
   点名在真实链路里除自身验收外均是「变更卡点了别的技能」的误读，落成节点名 + 别的
   技能 id 的错档任务，因此下一棒技能默认只认场景节点绑定与 payload 显式字段。
   - 档 1 显式标记（`目标技能 xxx` / `skill: xxx` / `skill_id=...`），可出现在全文；
   - 档 2 首句 `token + 接办/接手/处理/执行/审查/...` 动作词（首句之外顺带提及不作目标）；
   - 逐档取第一个命中的档：档内恰好一个已注册技能 → 选中；档内多命中才判歧义 →
     返回空回落 bound；本仓 `resolve_skill_dispatch` 解析不到（如跨仓同名 repo 技能
     在活跃名集合里误判）→ 不下发，回落 bound；
3. 都没有 → 返回空，调用方保持既有会话 / 场景节点绑定（`origin=bound`）。

## 落点

| 位置 | 改动 |
|------|------|
| `routes/webhook.py::a2a_endpoint` | 在会话/场景绑定解析前先跑目标技能选择；命中则跳过 bound 覆盖；写入 `evt["_skill_origin"]`、`_env_extra["GRAPE_SKILL_ORIGIN"]`、`payload.skill_name/skill_id/skill_origin` |
| `webhook.py::_cross_pipeline_handoff` | 跨流水线交办同样先解析 context 点名技能，未点名才用目标节点绑定；事件与派发均带目标 skill |
| `api/a2a_dispatch.py::_resolve_continuation_target` | clarify 续跑同样 context 点名优先 |
| `pipeline/event_pipeline.py::_enqueue_pipeline_task` | 把 `evt["_skill_origin"]` 注入任务 env `GRAPE_SKILL_ORIGIN`；显式点名（context_named/explicit）优先于 #6104 QA 自动分流 |
| `engine/skill_materialize.py::verify_skill_execution_consistency` | 新增 `skill_origin` 入参，绑定技能按点名物化时 source 记 `context_named`/`explicit` |
| `engine/agent.py` / `engine/scheduler.py` / `event_pipeline._materialize_direct_workdir` | 一致性校验透传 origin，agent_logs 来源标注区分来源 |

## 兼容性

- 未点名（绝大多数存量调用）选择结果为空，行为与现状完全一致。
- 点名候选必须已注册（repo/official）且唯一，否则回落 bound 并告警，避免把
  描述性文字误当技能名。
- 不改 `run_a2a_dispatch`、任务入队、引擎选择等主链语义；仅在技能选择层加优先级。