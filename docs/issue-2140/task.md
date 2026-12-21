# Task: Issue #2140 — 任务拆解

- [x] 以 `dev-liufei` HEAD 为基线重建分支 `feat/issue-2140`
- [x] 红：新增 `tests/runtime/test_project_info_degraded_reason.py` 失败测试并提交
- [x] 绿：`src/domains/runtime/project_info/builder.py` 实现原因码枚举、空仓前置判定、各降级分支原因码写入
- [x] 适配 `tests/runtime/test_project_info_builder.py` 分支探测失败语义
- [x] 更新 `help/api/02-repos.md` + `docs/openapi/02-repos.md` 字段说明
- [x] 运行 project-info 相关测试回归
- [x] 推送分支并创建 PR（base=`dev-liufei`）
- [x] Issue 评论告知 + A2A 通知 QA
- [x] 按 QA 复审修正并重签 DCO 后重新推送