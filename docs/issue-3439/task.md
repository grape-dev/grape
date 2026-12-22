# Task: Issue #3439 任务拆解

- [x] T1 失败测试（红）：degraded_reasons/degraded_reason_text meta 字段、渲染「本节未生成/N/A（无对应内容）」区分、load_project_info 透传
- [x] T2 builder reason 归一化 + 各失败分支写入（与 #2140 机器码同表）+ 成功清空 + branches 回落记录
- [x] T3 渲染层 _cap/_build_graph_md/_build_capabilities_md 区分降级占位（更新 TestCapHelper 断言）
- [x] T4 prompt 降级提示消费机器码与人类可读说明；runbook 补 degraded 取证路径
- [x] T5 回归：tests/runtime/test_project_info_degraded.py + test_project_info_degraded_reason.py + test_project_info_builder.py + tests/mgmt/test_org_repo_map.py 全绿
- [x] T6 自审查（5 轴 + pre-pr 增量检查）→ rebase 到 dev-liufei → 评论 → A2A QA → tasks complete