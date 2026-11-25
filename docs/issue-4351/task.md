# Issue #4351 · 任务拆解（task）

| # | 任务 | 文件 | 完成判据 |
|---|------|------|----------|
| T1 | 来源判定原语 | `src/domains/mgmt/user/db.py` | `global_bot_token_source(provider)` 返回 platform_row/meta/file/platform_row_undecryptable/none，与 `get_global_bot_token_for` 同序；密文损坏不得折叠成 none |
| T2 | 域外导出 | `src/domains/mgmt/public/__init__.py` | `global_bot_token_source` 可经 public 调用（域外禁止直连 `mgmt.user.db`） |
| T3 | D91 告警去重 | `src/kernel/token_resolver.py` | `_warn_missing` 窗口内 1 条、滚动补汇总、文案含来源结论；`reset_global_bot_missing_dedupe()` 供测试 |
| T4 | 全空回执 | `src/api/git_repo_api.py::_repo_token` | 424 + `CREDENTIAL_NOT_CONFIGURED` + `credential_source` |
| T5 | 解析异常回执 | 同上 | 502 + `CREDENTIAL_RESOLVE_FAILED`（保留原语义，不再与「没配」混同） |
| T6 | 权限回执 | `src/api/git_repo_api.py::_vcs_req` | 上游 401/403 增 `error_code=TOKEN_PERMISSION_INSUFFICIENT`（状态码不变） |
| T7 | 测试-来源 | `tests/mgmt/test_issue_4351_global_bot_source.py` | 四档判定 + gitee/gitlab 泛型 |
| T8 | 测试-去重 | `tests/kernel/test_issue_4351_global_bot_missing_dedupe.py` | 窗口/滚动/key 隔离/文案 四断言 |
| T9 | 测试-回执 | `tests/api/test_issue_4351_comment_credential_receipt.py` | 424/502/403 三档 |
| T10 | 文档 | `docs/issue-4351/{spec,plan,task}.md` | 已产出 |
| T11 | 门禁 | `make lint` / `scripts/check-arch.py` / 相关回归 | 全绿 |

提交拆分（每提交一个原子变更，commit message 全英文）：

1. `feat: #4351 expose path-A global bot token source for attribution`
2. `fix: #4351 dedupe path-A global bot token missing alerts by provider/repo`
3. `fix: #4351 return attributable codes for git-repo comment write failures`