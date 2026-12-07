# Issue #5978 — 任务拆解与状态

| # | 任务 | 状态 |
|---|------|------|
| 1 | `agent_tasks.pool_explicit` 字段 + schema + 迁移 202612040002 | 完成 |
| 2 | `engine_select.resolve_pool_explicit` 单点推导 | 完成 |
| 3 | 派发侧落标记：`_scene_pool_gate` / `_enqueue_pipeline_task` / a2a / pipeline_executor / pr_merged retry / chat | 完成 |
| 4 | 认领侧准入：`claim` + `claim_by_tag` 广播关闭分支放行显式集合（列缺失回落 #5326） | 完成 |
| 5 | 重派沿用标记（`_build_enqueue_kwargs` + 场景权威重建） | 完成 |
| 6 | 判死归因文案与 #5935 对齐 | 完成 |
| 7 | 测试（标记推导 / 认领 / 空集合反例 / 入队 / 重派 / 文案） | 完成 |
| 8 | 自审查 + 增量敏感扫描 + PR + A2A QA | 完成 |
| 9 | QA 复审整改 F1：显式分支加集合非空前置（claim / claim_by_tag） | 完成 |
| 10 | QA 复审整改 F4：`resolve_pool_explicit` 来源优先早退 | 完成 |
| 11 | QA 复审整改 F2：新增套件注册进 lint CI | 完成 |
| 12 | QA 复审整改 F3：PR body 回填实跑命令与收集数 | 完成 |
| 13 | QA 复审整改 F5：`_redispatch_vod_after_recommend` 重派入口透传 `scene_id` + `pool_explicit` + 该入口用例 | 完成 |
| 14 | QA 复审整改 F6：`_execute_autopilot_remote` 任务级绑定入队落 `pool_explicit=1` + `directed` 来源，补「广播关闭 + 自动化绑定可认领」用例 | 完成 |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_5978_pool_explicit.py \
  tests/runtime/test_issue_5326_broadcast_enabled.py -q
python3 scripts/check-arch.py
```