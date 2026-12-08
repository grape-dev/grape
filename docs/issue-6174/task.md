# Issue #6174 任务拆解

- [x] T1 `platform_card.platform_gates_workflow_write`：卡驱动门禁位（无新列/零 DDL）
- [x] T2 `credential_errors`：`WORKFLOW_SCOPE_REQUIRED`（424）+ 结构化 detail 单一真源
- [x] T3 `repo_manager`：删平台名字面量集合，`workflows_probe_supported` 改卡驱动；
      scope 探测注册表 `probe_workflow_token_scopes`
- [x] T4 `repo_manager`：`requires_workflow_write` 开关读写（rc 数据行，默认 false）
- [x] T5 `repo_manager`：`workflows_capability_for_credential` 按推送档位三态能力
- [x] T6 `mgmt/public` 跨域端口委托（runtime 域不直连 mgmt 实现）
- [x] T7 `branch_guard`：卡驱动判定 + `required` fail-closed + error_code
- [x] T8 `repos.get_repo_git_credential`：回执三态 + required 424 fail-fast（含 tko_ 档）
- [x] T9 `repos.set_repo_bot_token`：`requires_workflow_write` 可选写入 + 审计
- [x] T10 用例三件 + 覆盖矩阵（tests/mgmt/test_issue_6174_workflow_scope_required.py）
- [x] T11 回归：#3386 / #4301 / S103 / D105M / branch_guard 相关套件
- [x] T12 standards_check / replay_check / lint / check-arch 收尾证据