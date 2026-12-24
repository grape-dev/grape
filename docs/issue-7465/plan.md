# Plan: Issue #7465

## 设计要点

- `confirm_issue_done` 默认 `skip_stage_if_no_change=True`：状态 UPDATE 未命中即不写
  stage，从主路径消除半动作；指令通道两个调用点显式传 True，避免依赖默认值漂移。
- `set_issue_stage(done)`（`src/api/session_store.py`）前读取 `issue.status`：
  status ∈ (completed, cancelled) 才放行，否则 WARN 拒绝并返回 False。读取失败按空值
  保守拒绝；所有直接调用点（接口确认、巡检补偿等）统一受该层保护。
- 自愈落在巡检 leader 轮：`reconcile_done_stage_inconsistency` 只匹配
  `stage='done' AND status IN ('pending_review','awaiting_input')`，复用
  `_resume_stage_target(owner_agent)` 逐行 `set_issue_stage`，写后回读校验是否真实落库；
  跳过交付终态行，每行 WARN 留痕。
- 自愈函数放在 `issues_center`（状态写入单源），`patrol.py` 仅调度，避免巡检模块
  直接写状态表；单行失败继续其余行，读失败返回 0 不阻塞巡检。

## 验证

- `pytest tests/runtime/test_issue_7465_done_stage_guard.py`
- `pytest tests/runtime/test_developer_command_confirm_pending_review.py`
- `pytest tests/runtime/test_issue_1748_attachment_retention.py`
- 与 #7466 交叉四用例由成对 PR 的测试共同覆盖。