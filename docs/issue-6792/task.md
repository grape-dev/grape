# Task: Issue #6792

- [x] 新增 `no_progress_policy.py`：任务类型分档、reasoning 豁免、重派换引擎、成功率观测
- [x] `liveness.REASONING_EVENT_TYPES` 归一 `reasoning`/`thinking`/`thought`
- [x] `task_timeout.no_progress_timeout_sec` 接入任务类型分档（未归类回落 600s）
- [x] `scheduler._sweep_no_progress_tasks` 用 `stall_disposition` 裁决并记录重派/换引擎诊断
- [x] `_requeue_no_progress` 支持把重派指向替代引擎
- [x] `stall_observe.effective_threshold` 按任务类型放大，长耗时档不再二次 4x
- [x] 新增 `tests/runtime/test_issue_6792_stall_policy.py`（分档/豁免/重派换引擎/成功率）
- [x] 更新 `test_issue_5161` sre 种子静默时长以匹配长耗时档
- [x] 回归 5222 / 6726 / 2793 / 6049 / 4412 / 6466 / 6705 / 5161 / 3741 / 3772 / 4846 / 5273 / 5970 / 6745 全绿