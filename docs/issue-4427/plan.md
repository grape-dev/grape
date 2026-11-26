# Plan: Issue #4427

## 改动点

| # | 文件 | 改动 |
|---|------|------|
| 1 | `src/domains/runtime/agents/executor.py` | 新增 `_ACP_CONTEXT_ENV_PREFIXES`/`_ACP_SENSITIVE_ENV_SUFFIXES`/`is_acp_context_env`；`_ACP_CONTEXT_ENV_KEYS` 收敛为「非前缀键 + 敏感后缀契约键 + ORG_ISSUE_NUMBER + GRAPE_ISSUE_ID」；`_build_acp_envs` 增加前缀谓词放行 + 裁剪 WARNING（label 参数） |
| 2 | `tests/runtime/test_issue_4427_acp_context_env.py` | 新增单测：前缀透传 / 敏感后缀拒绝 / ORG_ISSUE_NUMBER·GRAPE_ISSUE_ID / VCS 凭据谓词回归 / WARNING 次数与内容 / 枚举键回归 / 调用点源级守卫 |

## 顺序与依赖

1. 谓词与枚举重构（等价行为，删除被谓词覆盖的重复枚举项）
2. `_build_acp_envs` 谓词放行 + WARNING，调用点 `_run_cloud_sandbox` 传 `label`
3. 单测（RED→GREEN：先写断言再实现收口）
4. 回归：`test_vcs_token_env_generic`、`test_issue_3905_env_contract_completion`、`test_agent_executor` 等

## 风险与缓解

- 前缀放行扩大沙箱可见变量 → 拒绝表覆盖 `_TOKEN/_TOKENS/_SECRET/_PASSWORD/_CREDENTIAL/_KEY/_KEYS`（含 `_API_KEY`/`_ENCRYPTION_KEY`）；`REPO_KEY` 精确豁免
- 「都是非凭据变量」是错的前提（PR #2289 QA S1）：`GRAPE_LINKED_REPO_TOKENS`/`GRAPE_API_KEY`/`GRAPE_DB_ENCRYPTION_KEY`/`GRAPE_CREDENTIAL_KEYS` 均为凭据形状，全部拒绝；`GRAPE_LINKED_REPO_TOKENS` 保持裁剪并用单测锁定
- `GRAPE_SESSION_TOKEN` 被谓词拒绝 → 枚举显式放行，单测锁定
- 裁剪 WARNING 打印值 → 仅键名 + 任务标签，单测断言值不出现

## 复审修复（PR #2289 QA 二轮）

- S1：`_ACP_SENSITIVE_ENV_SUFFIXES` 补 `_TOKENS/_KEY/_KEYS` + 新增 `_ACP_CONTEXT_ENV_EXEMPT_KEYS=("REPO_KEY",)`
- S2：单测补 `_TOKENS`/`_KEY`/`_KEYS` 家族拒绝断言 + `REPO_KEY` 豁免断言 + `GRAPE_LINKED_REPO_TOKENS` 行为显式锁定
- Sp2：`GRAPE_LINKED_REPO_TOKENS` 维持裁剪（不随前缀转发），spec/plan 措辞改为「前缀含凭据形状，由拒绝表兜底」
- Sp1：验收 1（云沙箱实跑 echo）本 PR 只到组装层单测，合入前需人工/云沙箱补验

## 验证

- `python3 -m pytest tests/runtime/test_issue_4427_acp_context_env.py ...`（38 passed）
- `make lint`、`python3 scripts/check-arch.py`（PASS）
- 谓词 RED 证据：旧后缀表对 `GRAPE_LINKED_REPO_TOKENS/GRAPE_API_KEY/GRAPE_DB_ENCRYPTION_KEY/GRAPE_CREDENTIAL_KEYS` 均返回 True，新表均 False，`REPO_KEY/REPO_OWNER` 仍 True
- 预存失败（`test_kills_silent_process_on_no_output`、`test_s37_pipeline_bot_identity`）经 stash 对照确认与本次改动无关
