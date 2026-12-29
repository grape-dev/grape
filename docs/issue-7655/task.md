# Issue #7655 任务拆解

- [x] 状态矩阵新增 `cancelled → processing`
- [x] `reactivate_issue` 支持 cancelled（含交付终态抑制）
- [x] A2A 取消门禁放行同幂等键重放
- [x] 幂等重放自动重新激活 cancelled Issue
- [x] awaiting-input / reactivate 409 指引改为会话可执行 reactivate
- [x] 同步 OpenAPI 描述
- [x] 回归用例（awaiting / reactivate / 同键重跑）
- [x] 自审查 + 七项门禁电池