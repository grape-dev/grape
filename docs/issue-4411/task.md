# Issue #4411 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| T1 | 错误码表补仓库名 + 端点，401 文案指向「仓库凭据」 | `src/kernel/credential_errors.py` | ✅ 完成 |
| T2 | 新增仓库凭据失效异常 + 401 识别工厂（`.url` / 消息 URL，剥 query） | `src/kernel/credential_errors.py` | ✅ 完成 |
| T3 | 适配器 HTTP 层 401 → 带 provider/endpoint 的仓库凭据错误 | `src/domains/mgmt/vcs/base.py` | ✅ 完成 |
| T4 | GitHub 仓库域委托 401 → 带 repo_key 的仓库凭据错误 | `src/domains/mgmt/vcs/github.py` | ✅ 完成 |
| T5 | 401 文案按凭据类型分流（仓库凭据档 + 会话档不串用） | `src/domains/runtime/vcs/token_error.py` | ✅ 完成 |
| T6 | git-repo 透传层 401 按凭据类型分流（`_IdentToken` 判据） | `src/api/git_repo_api.py` | ✅ 完成 |
| T7 | 保存并验证：401 / 通道异常分档稳定错误码 + verified 回执，验证前不落库 | `src/domains/mgmt/routes/settings.py` | ✅ 完成 |
| T8 | 到期信息 data-only 落 rc（`expires_at`），无 DDL/迁移 | `src/domains/mgmt/routes/settings.py` | ✅ 完成 |
| T9 | 仓库维度健康状态值对象（ok/soon/expired/unknown/none） | `src/domains/mgmt/user/credential_expiry.py` | ✅ 完成 |
| T10 | GET 设置接口回 `credential_health`（保留既有键） | `src/domains/mgmt/routes/settings.py` | ✅ 完成 |
| T11 | 控制台：健康状态徽章 + 「保存并验证」回执（成功/失败） | `src/api/frontend/app/src/views/SettingsView.vue` + i18n | ✅ 完成 |
| T12 | 新增用例：401 分类 / 保存并验证 / 热更新免重启 / 健康状态 | `tests/mgmt/test_issue_4411_repo_credential_diagnosability.py` | ✅ 完成 |
| T13 | 回归：既有 401 契约用例、token_error、3427 凭据用例 + `make lint` + `check-arch.py` | — | ✅ 完成 |

## 验证命令

```bash
python3 -m pytest tests/mgmt/test_issue_4411_repo_credential_diagnosability.py -q
python3 -m pytest tests/api/test_issue_4351_comment_credential_receipt.py \
    tests/api/test_issue_4992_labels_write_403_reasons.py \
    tests/mgmt/test_issue_3427_credential_read_errors.py \
    tests/kernel/test_token_error.py -q
make lint
python3 scripts/check-arch.py
```

## 执行结果（2026-12-08）

- T1–T13 全部落地；新增用例 28 条全绿（`tests/mgmt/test_issue_4411_repo_credential_diagnosability.py`）。
- 回归：`tests/api/test_issue_4351_comment_credential_receipt.py`、`tests/api/test_issue_4992_labels_write_403_reasons.py`、`tests/kernel/test_token_error.py` 全绿（89 passed 合并批次）。
- 基线红（**非本单引入**，`git stash push -- src` 同批取基线逐条比对确认）：`tests/mgmt/test_issue_3427_credential_read_errors.py` 的
  `test_create_task_rejected_upstream_beats_legacy_user_token` / `test_create_task_user_source_dedup_401_keeps_reauth` /
  `test_create_task_github_user_source_401_not_bot_502`；`tests/mgmt/test_s63_credential_family_card_driven.py` 4 例、
  `tests/mgmt/test_uc40_dual_authority.py` 1 例、`tests/mgmt/test_issue4301_push_capability_chain.py` 4 例；
  `tests/api/test_api_routes.py` + `tests/runtime/test_issue_395_bugfixes.py` 27 例（基线/本次失败集合 diff 为空）。
- 基线红（**非本单引入**，`git worktree add` 取基线 `cd768af314` 实跑逐条比对，失败签名一致）：
  `tests/js/test_issue_reopen_button.js`（断言 `async def reopen_issue(`，基线代码已是 `def reopen_issue(`）、
  `tests/js/test_qa_i18n_no_hardcoded_zh.js`（T1/T3：`BetaApply.vue` 模板中文、`TemplatesView.vue` 标签未 key 化）、
  `tests/js/test_repo_persist_on_refresh.js`（2 例：`Cannot read properties of null (reading 'fullName')`）。
  `scripts/check-all.sh` 的 JS 段因此红；Python 段（读点清单、i18n 键集、棘轮、契约）全绿。
- S63 源级守卫随迁：列名卡派生搬入 `_repo_credential_snapshot` 后，`test_s63_settings_repo_config_columns` 改指新家
  （并补「GET 必须走同源读口」断言），避免守卫悬空。
- 门禁：`make lint` PASS、`python3 scripts/check-arch.py` PASS、`kb_lint` ok。

## 完成判据

- 四条验收各有至少一条失败可复现的用例；
- 既有 401/403 契约用例零改动通过；
- `make lint`、`check-arch.py` 绿；
- PR 描述里写明「401 错误码按凭据类型分流」的语义变更决策（问题/选项/选择/代价/失效条件）。