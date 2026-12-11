# Task: Issue #6472

- [x] M1 回收前置终态校验：非终态任务（含 pending_self_report）保留工作区
- [x] M2 后台子进程存活引用：pgid 登记 / 读取剪枝 / 回收闸门接入 / executor 挂接
- [x] M3 重建入口：`rebuild_issue_workspace` + `POST /workspace/rebuild`（含凭据与快照恢复）
- [x] 回归测试：`tests/runtime/test_issue_6472_workspace_survival.py`（9 用例）
- [x] 既有测试回归（基线既有环境性失败与改动前一致）
- [ ] 创建 PR 并通知 QA