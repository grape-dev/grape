# Task: Issue #6728

- [ ] T1 失败测试：`tests/runtime/test_issue_6728_codearts_wrapper_target.py`（三态 + dispatch 归类 + 脚本告警 + grep 自检）
- [ ] T2 实现 `codearts.py`：`codearts_install_dir()` + `probe_wrapper_target()`
- [ ] T3 实现 `probe_dispatch.py`：127 归类 `ENGINE_WRAPPER_TARGET_MISSING`
- [ ] T4 实现 `codearts_cli_data_provision.sh`：target 自检告警
- [ ] T5 CI 登记 lint.yml + 全量用例通过
