# Issue #5222 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 事件分类与判定单点（四类时间戳口径、三态判定、豁免上限、诊断字段键集） | `src/domains/runtime/engine/liveness.py` | done |
| 2 | `task_messages` → 四类时间戳读取（索引列过滤，不做时间函数运算） | `src/domains/runtime/engine/task_activity.py` | done |
| 3 | 任务侧 sweeper 切到有效进展判据 + 诊断追加新字段 | `src/domains/runtime/engine/scheduler.py` | done |
| 4 | 事件侧活跃探针与任务侧同源（有界 reasoning 豁免） | `src/domains/runtime/engine/cleanup.py` | done |
| 5 | 健康分透出无进展观测维度（不改计分语义） | `src/domains/runtime/engine/health_scorer.py` | done |
| 6 | worker 侧逐条事件采集 + `[progress]` 诊断日志 | `src/domains/runtime/engine/agent.py` | done |
| 7 | 双向回归 + seq=151404 回放用例 | `tests/runtime/test_issue_5222_progress_signal.py` | done |
| 8 | 阈值口径写入代码注释与运维文档 | `liveness.py` docstring、`docs/issue-5222/ops-threshold.md` | done |
| 9 | 门禁：相关 runtime 套件 + `make lint` + `scripts/check-arch.py` | — | done |

## 实施顺序依赖

`liveness`（判据/分类） → `task_activity`（读取） → `scheduler` / `cleanup`（消费） →
`health_scorer` / `agent`（观测） → 测试与文档。

## 未纳入（Out of Scope）

- 重派后工作区重建与旧执行终止（#5161 / #4903）；
- 会话未建立（#5057）；
- 技能脚本周期进展输出（#4877）；
- 引擎选型、后端 failover。