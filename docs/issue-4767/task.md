# Tasks: Issue #4767

- [x] T1 failure_info 链路支持 error_code（build/parse/finalize）
- [x] T2 runtime.py 拆出 `_assemble_llm_credentials` + 分类/结构化记录/短退避重试
- [x] T3 真缺凭据 payload 增 error_code=LLM_CRED_MISSING（文案不变）
- [x] T4 FailBody / fail-v2 / runtime_task_fail / client.fail error_code 透传
- [x] T5 cloud_worker 分流上报 + error_code 随 fail 上报
- [x] T6 service.fail_task error_code 回填 task_errors / failure_info
- [x] T7 新增单测 tests/runtime/test_issue_4767_env_assembly_errors.py（9 例）
- [x] T8 回归 + make lint + check-arch（无新增失败）
- [x] T9 提交 / PR / A2A QA
