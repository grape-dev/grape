# Task：Issue #5980 执行清单

- [x] T1 能力矩阵：`criteria_repo_write` 能力位（仅 API Key）+ `repo:criteria_write` scope
- [x] T2 判定单一源：`auth_caps.criteria_repo_write_denial()`（能力位 ∧ 名单）
- [x] T3 名单模块：`src/kernel/criteria_repo.py`（`GRAPE_CRITERIA_REPOS`，无通配符，fail-closed）
- [x] T4 错误分层：3 个稳定 error_code（403×2 / 424）与可行动文案
- [x] T5 端点：`_criteria_repo_platform_token`（用户 PAT + 审计）、provider 反解、bot 闸豁免
- [x] T6 回执：git-credential 响应带 `criteria_repo`，供 CLI/审计区分档位
- [x] T7 测试：新增 `tests/mgmt/test_issue_5980_criteria_repo_credential.py`
- [x] T8 测试：`tests/test_auth_caps.py` 矩阵/scope 同步
- [x] T9 测试：`test_issue_3620_takeover_git_credential.py` 契约更新（稳定 error_code）
- [x] T10 文档：`docs/issue-5980/{spec,plan,task}.md` + `docs/git-credential-criteria-repo.md`
- [ ] T11 CLI 侧「注入失败不回落 native git」（`grape-dev/grape-cli`，独立仓库 PR）
- [x] T12 门禁：pytest（本 Issue 相关套件）+ `make lint` + `scripts/check-arch.py`