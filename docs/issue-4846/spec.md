# Spec: Issue #4846 — no-progress 收口失败任务的引擎归属与聚合可见性

> 来源：Issue Agent Spec（评论 204707386）| Developability: ready | 本文档为开发落地副本

## 目标
修复「no-progress 重派归零 runtime_id → 重派后未被再认领 → sweeper 收口 failed →
凭据/设备两聚合视图永久不可见」的漏计。保留最后执行引擎、读口双口径兜底、
失败指标归因非 0，正常 claim 路径 runtime_id 语义不变（重派仍复位）。

## 范围（In）
1. `scheduler._requeue_no_progress`：归零 runtime_id 前把原值写入 errors 诊断槽
   （`last_runtime_id` 键）；原值为 0 时沿用前一轮旧值（多轮重派不丢归属）。
2. `scheduler._finalize_no_progress`：收口 failed 后按「当前 runtime_id，否则
   last_runtime_id」回填任务行（仅 runtime_id=0 的 failed 行），并以该值调用
   `record_task_failed`。
3. `routes/runtime.py`：新增单一来源归属函数 `_terminal_task_ids_by_event_engine`
   ——runtime_id=0 的终态任务按 event_seq 关联 `events.runtime` 实例名，
   经 `resolve_instance_id` 解析引擎归属（批量一次查询，无 N+1）。
4. 两读口接入：`GET /runtimes/{rid}/tasks`、`GET /credentials/{cid}/tasks`，
   `--status` 过滤口径一致。
5. 回归用例：`tests/runtime/test_issue_4846_no_progress_attribution.py`。

## 范围（Out）
- #4809 僵尸沙箱治理；#4814 容量前移；#3426 列缺失；#3772 扫描游标。
- 正常 claim 路径 runtime_id 语义变更。

## 关键决策
| 决策 | 选择 | 理由 |
|---|---|---|
| last_runtime_id 存储位置 | errors 诊断槽独立键 | 零迁移成本；JSON 向后兼容 |
| 收口回填 | 写回任务行 runtime_id | 终态行回填不影响 claim 复位惯例；busy 槽释放在终态写入时已按当时值完成 |
| 兜底归属实现 | 单一来源函数 + resolve_instance_id | 两视图共用；与事件详情兜底同源（双名匹配 + 可用性过滤） |
| 兜底范围 | 仅 runtime_id=0 且终态 | 小子集；非终态任务不走兜底，避免活动任务误入引擎视图 |

## 验收
- [x] 回归场景「requeue 后不再被认领 → sweeper 收口 failed」两视图可见
- [x] `--status failed` 计数口径一致
- [x] `record_task_failed` 上报 runtime_id 非 0
- [x] 正常 claim 路径语义不变（重派仍复位）
- [x] 现有 no-progress / repogit / 3482 / 2245 守卫套件通过
