# Spec：Issue #5980 — 受控判据仓 git 写通道（技能自进化沉淀）

> 目标分支：`arch-weekly-11-yaw`；实现分支：`feat/issue-5980`
> 上游 Spec：Issue #5980 评论 206933292（v2 定稿）

## 1. 背景与问题

`grape git` 的凭据注入端点（`GET /api/repos/{owner}/{repo}/git-credential`）只认
**会话级临时 token（tk_/tko_）**：能力矩阵 `src/api/auth_caps.py` 把
`repo_session` 只登记给 `session_token` / `takeover`，API Key / JWT / internal 一律
`False`，端点入口直接 403（无 `error_code`）。

tk_ 与**任务仓**绑定（`scene_policy.GIT_CREDENTIAL` 要求同仓），技能自进化要写的
却是**独立判据仓**（如 `And-ZJ2/my-grape-skills`）——于是：

1. 用户级 API Key 被 403 拒绝（`Git 仓库接口仅支持会话级临时 token…`）；
2. CLI 收到 403 后**回落 native git**，无凭据执行 → 私有判据仓零输出，自进化建议无法落库。

## 2. 目标

- 为「受控判据仓」提供一条可用的 git 写凭据通道（至少一种形态端到端可用）；
- 拒绝/失败一律稳定 `error_code` + 可行动文案（复用 #3427 `credential_errors` 分层）；
- 不再静默无凭据回落（服务端给结构化拒绝，CLI 侧据此显式失败）；
- 能力矩阵单一事实源（ADR-2）扩展，矩阵改动同步 `tests/test_auth_caps.py`。

## 3. 方案（选型 A：用户级 API Key + 判据仓名单 + 审计）

| 层 | 落点 | 内容 |
|----|------|------|
| 能力位 | `src/api/auth_caps.py` | 新增 `criteria_repo_write`：**仅 API Key = True**；其余类型 False（fail-closed）。不放开 `repo_session`——那会顺带解锁 workspace / git-repo 透传整类端点 |
| 动作 scope | `src/api/auth_caps.py` | API Key 增加 `repo:criteria_write`（动作级登记） |
| 名单 | `src/kernel/criteria_repo.py` | `GRAPE_CRITERIA_REPOS`（逗号/空白分隔，`provider:owner/repo`，无前缀默认 gitcode；**不支持通配符**；未配置 = 空名单 = 全拒） |
| 判定单一源 | `auth_caps.criteria_repo_write_denial()` | 能力位 ∧ 名单，返回稳定拒绝码；端点不自拼比较 |
| 端点 | `src/domains/mgmt/routes/repos.py::_criteria_repo_platform_token` | 下发**该用户自己的平台 PAT**（非仓库 bot），写审计日志 `criteria_repo_git_write`；失败走 `credential_error_detail()` |
| provider 解析 | `repos._repo_provider` | API Key 无会话 repo_key → 按名单反解 provider（`github:o/r` 判据仓不被默认 gitcode 吞掉；重名则不猜，要求显式前缀） |
| 错误分层 | `src/kernel/credential_errors.py` | `CRITERIA_REPO_WRITE_NOT_GRANTED`（403）/ `CRITERIA_REPO_NOT_ALLOWED`（403）/ `CRITERIA_REPO_USER_PAT_MISSING`（424） |

### 3.1 为什么下发用户 PAT 而不是仓库 bot token

判据仓不在任务仓域内，且它不属于「平台托管仓」。bot 代签会把「用户意图写判据」变成
「机器身份写」，提交署名与审计归属都失真。API Key 只用来**证明调用者是谁**，真正
的 git 凭据仍是该用户绑定的平台 PAT（与 Web 端以本人身份 git push 等价）。

### 3.2 拒绝语义（fail-closed）

| 情形 | HTTP | error_code | 文案指向 |
|------|------|-----------|---------|
| 凭据类型无 `criteria_repo_write`（JWT/internal/未知） | 403 | `CRITERIA_REPO_WRITE_NOT_GRANTED` | 用 API Key（`GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN`） |
| API Key，但目标仓不在名单 | 403 | `CRITERIA_REPO_NOT_ALLOWED` | 维护者逐仓登记 `GRAPE_CRITERIA_REPOS`，或改用平台 API |
| 名单命中，但用户未绑 PAT | 424 | `CRITERIA_REPO_USER_PAT_MISSING` | 个人设置绑定平台账号/PAT |
| 用户凭据解析异常 | 502 | `CREDENTIAL_RESOLVE_FAILED` | 服务端链路异常（带 stage） |

## 4. 替代沉淀通道（验收项 3）

平台 API `POST /api/skills/upload`（scope=repo）走 `get_current_user_or_api_key`，
API Key 直接可用、不经 git 凭据端点——这是**已可用**的替代路径（`repo:criteria_write`
之外的兜底）。文档 `docs/git-credential-criteria-repo.md` 给出两者对照与取舍。

## 5. 验收标准映射

| 验收 | 落点 |
|------|------|
| 受控判据仓 push/ls-remote 经受控凭据路径成功 | `_criteria_repo_platform_token` + 用例 A |
| 失败有稳定 error_code 与可行动文案 | `credential_errors` 新增 3 码 + 用例 B/C/D |
| 至少一条替代沉淀通道 | 平台 API `skills/upload`（API Key 通道）+ 文档 |
| 矩阵改动同步测试、现有测试通过、新增覆盖 | `tests/test_auth_caps.py` + `tests/mgmt/test_issue_5980_criteria_repo_credential.py` |

## 6. 非目标

- 不重构整体鉴权；不改变 tk_ 对任务仓的作用域语义；
- 不修复 #3600（过期 tk_ 专项），只共用错误分层；
- 不治理判据内容与自进化判定逻辑本身。

## 7. 残余项（需独立仓库）

CLI 侧「注入失败即显式失败（不回落 native git）」的改动位于 `grape-dev/grape-cli`
（`grape_cli/commands/git.py`）。本 Issue 的工作区只包含 `grape-dev/grape`（无关联仓
worktree，且 tk_ 不能跨仓换券到 grape-cli），因此 CLI 侧改动需在该仓单独提交 PR；
服务端本次已提供其所需的结构化拒绝（`error_code` + 可行动文案）与成功路径
（`criteria_repo: true`）。