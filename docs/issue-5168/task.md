# Tasks: Issue #5168

- [x] a2a-redo 入口传 `source_event_seq` 与结构化 `compensated_by`。
- [x] /api/a2a 补发分支解析源事件并继承 `pr_number`/`issue_number`。
- [x] 回填 `source_seq`/`ref_seq` 指向被补发源事件 seq（非 0）。
- [x] 源事件缺 `pr_number` 置 `source_pr_number_missing=true` 并在响应提示。
- [x] 源事件不存在/不可读/跨仓显式报错，不降级。
- [x] 新增补发与缺 PR 边界测试，跑通关联 A2A 回归。
- [x] `check-arch` 通过；`make lint` 仅命中既有无关重名（sandbox/ledger.py）。- [x] 二轮复审：触发口径收敛为仅 manual，并补 patrol+source_seq 不进入分支的回归。
- [x] 二轮复审：源事件解析移到鉴权之后。
- [x] 二轮复审：补 `source_event_issue_mismatch` 校验与用例。
- [x] 二轮复审：manual 允许源事件继承 `issue_number` 并校验继承后非空。
- [x] 二轮复审：队列 payload 与队列/终态响应透传补发结构化字段与缺 PR 提示。
