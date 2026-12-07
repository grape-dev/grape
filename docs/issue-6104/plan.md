# Plan: Issue #6104 — qa 事件按被审对象类型分流技能绑定

> Target Branch: `weekly-mys`

## 改动点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/qa_review_skill_routing.py` | 新增纯函数分流模块：`parse_platform_skill` / `is_skill_artifact_path` / `classify_review_target` / `route_qa_review_skill` / `extract_review_signals` |
| `src/domains/runtime/pipeline/event_pipeline.py` | 新增 `_apply_qa_review_skill_routing`；`_enqueue_pipeline_task` 入队口统一调用（agent_type=qa） |
| `.grape/skills/qa/auto-testing/grape-skill-validator/SKILL.md` | 增加非 skill 产物降级分支说明 |
| `.grape/skills/qa/auto-testing/grape-skill-validator/references/validator-runbook.md` | Step 3.5 增加降级判定与等效机器验证口径 |
| `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md` | 固化分流判据（platform_skill / 产物类型） |
| `tests/runtime/test_issue_6104_qa_skill_routing.py` | 新增分流 / 降级用例 |

## 关键决策

1. **唯一入队口接入**：不在多个 `_match_pr_subscription` / `_dispatch_*` 点重复改，
   集中在 `_enqueue_pipeline_task`，所有 qa 派发路径（A2A / PR 订阅 / 订阅兜底 /
   重派 / vod）一次覆盖，避免双实现漂移。
2. **skill_id 归零**：场景节点权威 `skill_id` 会在 `resolve_skill_dispatch` 阶段优先
   命中检查器，分流转 `qa` 时必须归零 id，否则名字路由被 id 覆盖。
3. **只换检查器**：仅当当前绑定属于 `SKILL_VALIDATOR_SKILLS` 且目标非技能时才替换，
   场景显式绑定的其它专用检查技能（架构守卫等）保持不变，避免语义回归。
4. **信号缺失保守**：没有 `platform_skill` 也没有 diff 文件清单 → unknown → 保持原
   绑定，不把技能类 PR 误送通用流程。
5. **fail-open**：分流模块异常只告警并沿用原绑定，不阻断派发。
6. **信号可用性（复审整改）**：A2A 落库 payload 不透传任意键 → 在纯函数层解析
   `context` 里的 `platform_skill=true|false`；A2A / 重派无预取 diff 清单 →
   qa 入队唯一口按 PR 号 best-effort 补取 `pulls files` 回填 `_pr_diff_files`；
   显式 `platform_skill` / `_pr_diff_files` 透传落库。审计落库只在 target 非
   unknown（显式声明或已改绑）时写，避免 unknown 热路径每轮多一次 DB 写。
7. **skill 目录探测收紧**：只认仓库根 `skills/` 与任意位置 `.grape/skills/`，
   `docs/skills/...` 等嵌套同名目录不再误判为 skill 产物。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 分流误判导致技能类 PR 走通用流程 | `platform_skill` 显式声明优先；无信号不动作；技能产物探测覆盖 SKILL.md / 目录配套 |
| 通用技能 `qa` 在部分仓不可解析 | 解析失败由既有技能门禁/兜底链路处理；分流只改名字不改派发主体 |
| 场景自定义检查技能被覆盖 | 只替换 `SKILL_VALIDATOR_SKILLS` 白名单 |

## 验证

- `python3 -m pytest -q tests/runtime/test_issue_6104_qa_skill_routing.py`
- 相关 runtime 回归 + `make lint` + `python3 scripts/check-arch.py`