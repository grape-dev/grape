# Spec: Issue #4427 — hermes 云沙箱 ACP 通道环境变量白名单漏 REPO_OWNER

> 权威 Spec 已由 Issue Agent 发布于 Issue #4427 评论（comment 203907425），本文件为开发侧留存副本索引。

## 目标

修复 hermes 引擎 + 云沙箱（ACP 通道）任务下发沙箱时仓库上下文变量被白名单裁剪的问题，使 `$REPO_OWNER` 等按服务端注入值可读；「注入但被裁剪」可被 WARNING 观测。

## 范围（In）

- `src/domains/runtime/agents/executor.py` 的 `_ACP_CONTEXT_ENV_KEYS` 与 `_build_acp_envs`
- 新增「注入但被裁剪」WARNING（仅键名 + 任务标签，每任务一次）
- 对应单测：`tests/runtime/test_issue_4427_acp_context_env.py`

## 方案（B：谓词式放行）

- 前缀谓词 `is_acp_context_env`：`REPO_*`/`GRAPE_*` 前缀放行 + 敏感后缀拒绝表（`*_TOKEN`/`*_TOKENS`/`*_SECRET`/`*_PASSWORD`/`*_CREDENTIAL`/`*_KEY`/`*_KEYS`，`_KEY` 覆盖 `*_API_KEY`/`*_ENCRYPTION_KEY`），与 `vcs.clone_endpoint.is_vcs_token_env` 同风格。
  - 「前缀放行」不等于「都是非凭据变量」：`REPO_*/GRAPE_*` 命名空间里确实存在凭据形状的键（`GRAPE_LINKED_REPO_TOKENS`/`GRAPE_API_KEY`/`GRAPE_DB_ENCRYPTION_KEY`/`GRAPE_CREDENTIAL_KEYS`），全部由拒绝表拦下（PR #2289 QA 复审 S1）。
  - `REPO_KEY` 以 `_KEY` 结尾但语义是仓库标识（`gitcode:owner/repo`），由 `_ACP_CONTEXT_ENV_EXEMPT_KEYS` 精确键名豁免——验收 1 依赖它。
  - `GRAPE_LINKED_REPO_TOKENS`（关联仓 bot token 明文 JSON）**保持裁剪**，不随前缀扩展（QA 复审 Sp2）：这是既有行为，凭据面收敛另案设计注入通道；单测显式锁定拒绝。
- `_ACP_CONTEXT_ENV_KEYS` 仅保留非前缀键与带敏感后缀的契约键（`GRAPE_SESSION_TOKEN`）；`ORG_ISSUE_NUMBER` 补入枚举；`GRAPE_ISSUE_ID` 保留供 #3905 源级守卫。
- `_build_acp_envs` 组装序：基础 env → plain 键 → 前缀谓词 → 枚举键 → VCS 凭据谓词 → 裁剪 WARNING。

## 验收

1. 沙箱任务内 `echo "$REPO_OWNER|$REPO_NAME|$REPO_KEY"` = `grape-dev|grape|gitcode:grape-dev/grape`
2. `ORG_ISSUE_NUMBER` / `GRAPE_ISSUE_ID` 有注入即有值
3. 本机 worker 与 opencode 路径行为不变（回归）
4. 构造未覆盖变量时 WARNING 仅一次且含键名与任务标识
5. 单测断言前缀透传、敏感后缀拒绝、VCS 凭据谓词不变；现有测试全通过

> 验收 1 的验证边界：本 PR 只覆盖到组装层单测（`_build_acp_envs` 输出键值），云沙箱内实跑
> `echo "$REPO_OWNER|$REPO_NAME|$REPO_KEY"` 需在云沙箱 worker 侧执行，合入前由人工/云沙箱补验
> （QA 复审 Sp1）。
