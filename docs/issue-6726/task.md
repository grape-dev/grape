# Task: Issue #6726

- [x] scheduler：`reasoning_active` 守卫，豁免重派/耗尽/判死
- [x] 诊断码：`NO_PROGRESS_REASONING_IDLE`（窗内）/ `NO_PROGRESS_REASONING_HELD`（超上限）
- [x] 真挂起三条件（无心跳 + 无工具活动 + 无 reasoning）路径保持
- [x] 新增 `tests/runtime/test_issue_6726_reasoning_hold.py`（样本回放 + 真挂起对照）
- [x] 更新 #5222 超豁免用例与 ops-threshold 口径
- [x] 回归：5222 / 6049 / 6705 / 2793 / 3741 / 5161 / 5970 / 4846 全绿
- [x] 发布覆盖：`ab34ba1183` 已在 weekly-mys/dev-zj/main/daily 历史；线上样本显示旧豁免值 → 部署未覆盖