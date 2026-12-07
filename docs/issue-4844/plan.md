# Plan — Issue #4844

## 变更点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/vcs/release_guard.py` | 新增 `REASON_CROSS_REPO` + hint；`authorize_cross_issue()` 支持 `cross_repo` 受控授权（同号不同仓也探测）、跨仓拒绝独立因由；`_audit_cross_issue()` 增 `source_repo_key`/`target_repo_key` 并兼容缺列存量库 |
| `src/api/git_repo_api.py` | `_release_guard_scope_ok` 拆分出三态 `_release_guard_scope_state()`；新增 `_release_guard_cross_repo()`（服务端判定来源身份）、`_with_cross_repo_source()`（来源链接回填）；`_release_guard_reject()` 支持跨仓分支并映射 403 `CROSS_REPO_DENIED`；`CommentBody`/`IssueCreateBody` 增 `cross_link`/`source_repo`/`source_issue`；comments create/update 与 issues create 接线 |
| `src/domains/runtime/migrations/release_guard_cross_repo_columns.py` | 新迁移 202611260012：审计表补 source/target repo_key（幂等 + post_check） |
| `src/domains/runtime/migrations/release_guard_audit_table.py` | 新装库 DDL 直接带两列 |
| `src/api/db_setup.py` | 字面量登记 202611260012；另修正基线已撞号的 202611260011（normalize-org-scene-node-labels → 013） |
| `src/api/frontend/shell/openapi.json` | 重新生成契约副本（新增三字段可被发现） |
| `tests/runtime/test_issue_4844_cross_repo_link.py` | 新增 21 条用例 |
| `tests/runtime/test_issue_4446_release_guard_cross_issue.py` | `foreign scope` 用例断言随语义细分更新（409 → 403 `CROSS_REPO_DENIED`） |

## 设计要点

1. **作用域三态**：`same_repo` / `cross_repo` / `not_applicable`，只依据会话 token 的 `repo_key`
   （不看请求里的 owner/repo 字面量，否则等于客户端自称）。
2. **受控入口**：`cross_link=true`（服务端派生来源仓+任务 Issue 号）或显式
   `source_repo`+`source_issue`（必须与会话一致，否则 403）。同仓请求不受影响。
   来源单号只能由服务端解析：任务号不可确定（chat / 无任务上下文）时显式声明的
   `source_issue` 不可采信（`reason=source_issue_unknown`，403），**不注入来源块**。
3. **探测**：跨仓放行同样要求目标仓 Issue 存在（探测在目标仓），探测异常/未提供通道 → fail-closed；
   **同号不同仓不算同单**（跳过 `target==task` 早退）。
4. **拒绝语义**：授权拒绝 → 403 `CROSS_REPO_DENIED`（`reason=cross_repo`）；一致性冲突 → 409
   `ISSUE_ASSERT_MISMATCH`（`reason=target/anchor/title/related`），旧码保留。
5. **回填**：放行后把 `> Source: \`owner/repo#N\` — 跨仓归并/转交留痕（服务端自动回填来源链接）`
   追加到正文/评论，已含同标记则不重复（幂等）。
6. **审计**：一行 DB 行 + INFO 日志，字段含 `source_repo_key`/`target_repo_key`；缺列时退回旧列插入。

## 验证

- `pytest tests/runtime/test_issue_4844_cross_repo_link.py tests/runtime/test_issue_4446_release_guard_cross_issue.py
  tests/runtime/test_issue_2225_release_guard.py tests/api/test_migration_track_guard.py`
- `python3 scripts/check-arch.py`（R5/R6/R7/R8）
- `ruff check --select F821,F811,E9`（改动文件）
- `make lint`（除基线既有 `org_repos.py` F821 外无新增）

## 基线既有问题（非本次引入，已在 PR 说明）

- `arch-weekly-11-yaw` 上 `202611260011` 被两条迁移同号登记（takeover 与 normalize）。
- `src/domains/mgmt/routes/org_repos.py:259` F821 `log` 未定义。
- 部分既有测试与实现漂移（如 `token_resolver.create_provider` 已改名）。