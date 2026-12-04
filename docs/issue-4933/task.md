# Task: Issue #4933

- [x] T1 `cascade_resume` 模块（标记 / 识别 / 复活换发 / 交付探测）。
- [x] T2 `update_task_status` 仅对 report_missing 级联取消写标记且不即时撤销 tk_。
- [x] T3 仅带标记的旧任务重派时给新任务补写 `resume-from-cascade` 溯源标记。
- [x] T4 tasks complete 对带标记的 cancelled 任务自动恢复。
- [x] T5 a2a 对「已取消但上游已交付」自动恢复。
- [x] T6 scheduler 无会话自动重派换发 tk_。
- [x] T7 同 worker 关联链隐式跨单授权。
- [x] T8 回归 `tests/runtime/test_issue_4933_cascade_resume.py`（10 条，含用户终止不被复活）。