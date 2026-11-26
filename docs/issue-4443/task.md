# 任务拆解：Issue #4443

| # | 任务 | 产物 | 验收 |
|---|------|------|------|
| T1 | 候选探测纯函数：`probe_claim_candidates()`（tag ∧ scope 三态判定） | `queue_starve.py` | 无 tag 能力 → `no_tag_capability`；有 tag 无覆盖 → `no_scope_coverage`；有覆盖 → 空 reason；注册表 0 行 → 空 reason |
| T2 | 派发前置闸门：`apply_structural_gate()`，`enqueue_task` 接线 | `queue_starve.py` + `service.py` | 结构性空 → `failed` + 结构化 `result_text` + 事件终态 |
| T3 | 龄期扫描：`sweep_queue_starved_once()`，软阈值 warn-once + 指标，硬阈值 `cancelled` | `queue_starve.py` + `cleanup.py` | 多次扫描只 WARN 一次；超硬阈值转 `cancelled` |
| T4 | 指标出口：`grape_task_queue_starved_total{pool_tag,repo_key}` | `observability/__init__.py` | 计数 +1，异常不拖垮主链路 |
| T5 | 场景能力校验分级：新建 400 / 存量 WARN | `mgmt/routes/scenes.py` | 声明 sre 节点但无 sre 能力引擎 → 新建 400、更新 WARN |
| T6 | 单测：结构性空 / 瞬态不误杀 / 软硬阈值 / warn-once / 场景分级 | `tests/runtime/`、`tests/mgmt/` | `pytest` 全绿 |
| T7 | 自审查 + 开源前置增量检查（黑名单 / 敏感扫描 / commit 文案全英文） | 审查记录 | 两条均通过才建 PR |
| T8 | 建 PR + Issue 评论 + A2A 通知 QA | PR | base=`arch-weekly-11-ljt` |
| T9 | QA 复审 Required 修复：提交归属 / 事件终态映射 / runtime 域校验 / 能力空表瞬态 / 测试隔离 | 代码 + 单测 | 见 `plan.md` §5 |

依赖顺序：T1 → T2/T3 → T4 → T5 → T6 → T7 → T8。

回归口径（生产）：`SELECT COUNT(*) FROM agent_tasks WHERE status='queued' AND created_at < UTC_TIMESTAMP()-INTERVAL 1 HOUR`
恒为 0，或每条均有 `result_text` 诊断。