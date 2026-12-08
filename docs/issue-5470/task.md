# Tasks: Issue #5470

- [x] service.py：新增 all_busy 宽限 env 常量与 marker
- [x] service.py：`_recent_release_count` 按 runtime_id + 时间窗统计终态释放（读失败返回 None）
- [x] service.py：`_all_busy_grace_decision` 复用 unclaimed 同款 marker + 写后校验 fail-closed，只授一次
- [x] service.py：id 轨 all_busy 分支接入决策 + 真容量不足 WARNING 容量告警/扩池建议
- [x] service.py：selector 轨复用同一决策（`_selector_candidate_engine_ids`）
- [x] tests：新增 `test_issue_5470_all_busy_capacity_grace.py`（6 用例）
- [x] 回归：5360 / 3635 / 1487 全通过
- [x] 门禁：make lint、scripts/check-arch.py- [x] 复审：终态集合复用 TASK_TERMINAL_STATUSES（timeout_failed/blocked）
- [x] 复审：收敛 selector 候选与双轨 all_busy 决策块；去掉重复 datetime import
- [x] 复审：授予 UPDATE 加 marker 缺省谓词（并发单赢）；marker 按排队 episode 生效/清理
- [x] 复审：告警复用释放数 + 批量查引擎信息（去 N+1）
- [x] 复审：补 exhausted/selector 判死告警读失败/并发/告警字段用例
