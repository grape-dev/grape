# Tasks: Issue #6815

1. [x] 抽取 `_prefilter_completed_tasks` 共享纯谓词预过滤（红测试先行：共享快照与原两检测内联谓词等价）。
2. [x] `detect_no_handoff_tasks` 相位级短路 + 共享证据判定（红测试先行：零候选轮零行级查询）。
3. [x] `detect_broken_chains` 接受注入的 prefiltered/evidence，无候选分支提前退出（判定语义不变）。
4. [x] `_run_patrol_once_inner` 窗口快照一次构建注入两检测。
5. [x] 回归：零候选 / N 候选（findings 逐字段等价）/ fail-open 用例 + 全量 patrol 测试。

提交拆分（TDD 红/绿）：test(#6815) 零候选短路失败测试 → feat(#6815) 相位级短路实现；
test(#6815) N 候选等价回归 → feat(#6815) 窗口快照复用。
