# Task Breakdown: Issue #4427

- [x] T1 谓词重构：`is_acp_context_env`（前缀放行 + 敏感后缀拒绝），`_ACP_CONTEXT_ENV_KEYS` 收敛（保留 `GRAPE_SESSION_TOKEN`/`ORG_ISSUE_NUMBER`/`GRAPE_ISSUE_ID`）
- [x] T2 `_build_acp_envs`：前缀谓词放行 + 裁剪 WARNING（仅键名+label，每任务一次）；`_run_cloud_sandbox` 调用点传 label
- [x] T3 单测 `test_issue_4427_acp_context_env.py`（30 用例：透传/拒绝/回归/可观测/源级守卫）
- [x] T4 回归验证：`test_vcs_token_env_generic`、`test_issue_3905_env_contract_completion`、`test_agent_executor`、`test_agent_env_*`；`make lint` + `check-arch.py`
- [x] T5 自审查（5 轴 + pre-pr 增量检查）→ 提交 → push → 建 PR → A2A QA
- [x] T6 QA 二轮复审修复（PR #2289）：S1 拒绝表补 `_TOKENS/_KEY/_KEYS` + `REPO_KEY` 精确豁免；S2 补 `_TOKENS`/`_KEY` 家族拒绝与 `GRAPE_LINKED_REPO_TOKENS` 锁定用例；Sp2 该键维持裁剪；spec/plan 措辞纠偏（非「均为非凭据变量」）；Sp1 验收 1 云沙箱实跑留待人工补验
