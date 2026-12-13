# Tasks: Issue #6425

- [ ] T1 db：`managed_repo_credential_states` / `managed_repo_credential_state` / `set_managed_repo_host_user` / `reconcile_credential_host_status`
- [ ] T2 repos：`_filter_repos` 输出 `is_hosted`/`credential_missing`
- [ ] T3 repos：`host_repo` 成功出口完整性门禁
- [ ] T4 repos：`PUT /api/repos/{owner}/{repo}/host-user` 补绑托管人
- [ ] T5 settings：GET 返回完整性状态、PUT 后重算
- [ ] T6 前端 ReposView：缺推送凭据标记 + 补绑入口
- [ ] T7 scripts/repair_credential_missing_repos.py
- [ ] T8 pytest 回归 + 新增用例