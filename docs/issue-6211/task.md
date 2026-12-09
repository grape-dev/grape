# Issue #6211 任务拆分

- [x] T1 新增交付分支边界匹配 `_delivery_branch_matches`
- [x] T2 新增关联 PR head 探测 `_probe_remote_delivery_pr_head`（复用
      `delivery_verify.find_delivery_prs`，惰性 import）
- [x] T3 扩展 `_probe_remote_branch` 双口径，`_inspector_delivery_probe` 下传
      `issue_num`
- [x] T4 补充场景测试（slug 已交付 / PR head 已交付 / 双口径不命中 / 相邻编号）
- [x] T5 回归：`test_repogit`、`test_issue_3482_workspace_order`、
      `test_issue_2245_git_writable`、`test_issue_5139_remote_branch_delivery`
- [x] T6 `make lint`、`scripts/check-arch.py`