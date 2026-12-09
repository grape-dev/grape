# Issue #6233 — 任务拆解与结果

1. [x] 新增 `a2a_skill_selection.py`：显式字段 + context 点名解析、作用域校验、
       歧义回落。
2. [x] `/api/a2a` 入口接入目标技能选择，context 点名优先于会话/场景节点绑定。
3. [x] 跨流水线 handoff 与 clarify 续跑接入同一选择层。
4. [x] a2a_event / 任务书携带 `skill_name` / `skill_id` / `skill_origin`。
5. [x] 技能一致性校验与 agent_logs 来源标注区分 `context_named` / `explicit` / `bound`。
6. [x] 过渡期 runbook 指引（`runbook-context-skill-fallback.md`）。
7. [x] 测试：`tests/runtime/test_issue_6233_a2a_skill_selection.py`（7 用例）。
8. [x] 回归：skill materialize / handoff API / a2a dispatch / clarify / 工作区时序
       测试通过；`make lint`、`scripts/check-arch.py` 通过。