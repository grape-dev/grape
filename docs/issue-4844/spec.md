# Spec — Issue #4844 跨仓归并/转交时在目标仓既有 Issue 留痕

> 来源：Issue #4844（后台反馈 17816，vod-cli-crossrepo）｜Spec 基线：Issue Agent「Spec Document v1.1」
> Target branch: `arch-weekly-11-yaw`｜实现分支：`feat/issue-4844`

## Objective

让源仓任务会话能在**目标仓既有 Issue** 上追加来源/回归证据评论，并在归并/转交建单时由服务端回填
来源链接（`owner/repo#N`）；同时把「未授权跨仓」与「跨单一致性冲突」的拒绝语义拆开，跨仓放行
可审计（含来源仓/目标仓）。

## 现状

- 写路径统一经 `src/api/git_repo_api.py::_release_guard_reject()` → `release_guard.authorize_cross_issue()`。
- `allow_cross_issue=True` 的放行三条件中，第一条 `_release_guard_scope_ok()` 要求会话 token 的
  `repo_key` **等于目标仓库**。源仓会话（`gitcode:grape-dev/grape-skills`）写目标仓
  （`grape-dev/grape-cli`）时必然 `scope_ok=False` → 所有拒绝统一
  `409 ISSUE_ASSERT_MISMATCH reason=target`，「越权」与「跨单一致性冲突」不可区分。
- 审计表 `grape_t_release_guard_cross_issue_audit` 只有 `repo_key`（目标仓），无法表达源→目标。

## Scope

### In Scope
- 会话作用域三态（同仓 / 跨仓 / 不适用）+ 受控跨仓入口（`cross_link` / `source_repo`+`source_issue`）。
- 跨仓授权由服务端判定：来源仓身份 = 会话 token 的 `repo_key`，客户端声明只作校验。
- 来源单号**只**取服务端从会话解析出的任务 Issue：服务端无任务号时（chat / 无任务上下文 /
  伪 Issue id）客户端声明的 `source_issue` 一律不可采信 → 403（`reason=source_issue_unknown`），
  不回填来源、不写上游。
- 目标仓 Issue 存在性探测（fail-closed），放行落审计（source/target repo_key）。
- 归并/转交建单时服务端回填来源链接。
- 拒绝语义细分：403 `CROSS_REPO_DENIED`（`reason=cross_repo`）与 409 `ISSUE_ASSERT_MISMATCH` 并存。
- 不破坏本仓 `allow_cross_issue` 既有语义。

### Out of Scope
- 不改 VOD 归并判定算法；不做目标仓历史批量回填；不改前端呈现与文案。
- 不收紧「跨仓新建 Issue」（无目标号，属既有能力），只在其显式声明来源时回填链接。

## Acceptance Criteria

- [x] 源仓会话对目标仓既有 Issue 追加评论 2xx，评论带来源引用 `owner/repo#N`；
- [x] 归并/转交建单（`cross_link=true`）后目标 Issue 自动包含来源链接；
- [x] 跨仓写鉴权由服务端判定（客户端声称他仓 → 403），审计含来源仓/目标仓；
- [x] 未授权跨仓 403 `CROSS_REPO_DENIED`，跨单一致性冲突仍 409 `ISSUE_ASSERT_MISMATCH`；
- [x] 本仓 `allow_cross_issue` 行为与测试不变（仅 `foreign scope` 用例随语义细分更新断言）；
- [x] 新增测试覆盖并通过。

## 残余风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 跨仓面扩大 | High | 必须显式 `cross_link`；来源=会话身份；目标存在性探测 fail-closed；审计留痕 |
| 存量库审计表缺新列 | Med | 写侧捕获缺列 → 退回旧列插入并 WARNING；迁移 202611260012 补列（幂等） |
| 403 新码影响调用方 | Med | 仅作用于「跨仓」新路径；同仓 409 契约零变化；hint 给出改用受控入口的做法 |