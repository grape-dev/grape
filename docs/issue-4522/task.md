# Task: Issue #4522

- [ ] T1（红）：新增 `tests/runtime/test_issue_4522_event_terminal_first.py`，覆盖收尾顺序不变量、行为级零补偿、B 档短路与异常兜底。
- [ ] T2（绿 A）：`direct_executor.py` 收尾段改为事件终态先行；详写未落库时撤标记回退级联。
- [ ] T3（绿 B）：`cascade.py` 新增详写终态提交中标记；`service.py` 级联短路 + 原子收敛门让位。
- [ ] T4：运行新增用例与级联族回归，记录实测命令与结果。
- [ ] T5：自审查（5 轴 + 开源前置增量检查）后提交并创建 PR（base `dev-liufei`）。