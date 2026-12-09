# Task breakdown: Issue #5273

- [x] T1 核实 `semantic_batch_check.py` 归属（本仓零命中 → 跨仓依赖登记）
- [x] T2 `takeover.terminate_for_requeue`：吊销 tko_/tk_ + generation+1 + scratch handoff + takeover 事件
- [x] T3 `checkpoint.record_handoff/load_handoff`，`resume_context`/`inject_resume` 显式交接
- [x] T4 接线 scheduler/service/transient_retry/sweep_no_session（终止先于工作区预检/回炉事务）
- [x] T5 新增测试 `test_issue_5273_requeue_takeover.py`
- [ ] T6（跨仓）analysis-qa `semantic_batch_check.py`：`--subset` / 断点续跑 / 延迟选档
- [ ] T7 回归 #5161/#5165 用例 + lint + check-arch