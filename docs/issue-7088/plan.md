# Plan: Issue #7088

## Root Cause

`IssueCreateBody` 只有 `title`/`body`/`assignee`，`TaskCreateBody` 也没有 `priority`/`issue_type`：两条创建链路（代理 `gitrepo_issues_create` 与统一入口 `issues_create`）在模型层就把字段丢弃，上游只收到默认值。

## Changes

| 模块 | 改动 |
|------|------|
| `src/domains/runtime/vcs/issue_create_fields.py` | 新增字段归一/校验、平台原生映射、写后回读比对（共用） |
| `src/domains/runtime/vcs/providers/gitcode.py` | `issues.create` 规则：`priority → issue_severity`（字符串）、`issue_type → issue_type` |
| `src/domains/runtime/vcs/api_client.py` | `create_issue` 接收并映射字段 |
| `src/api/git_repo_api.py` | `IssueCreateBody` 增字段；代理建单校验 + 写入 + 回读核验；schema/description 更新 |
| `src/domains/runtime/routes/issues.py` | 统一入口解析/校验字段，透传 `TaskCreateBody`；`issues detail` 回读透出 `priority`/`issue_type` |
| `src/domains/runtime/issues_center.py` | `TaskCreateBody` 增字段；`_create_issue_unified` 透传；建单后回读核验 |
| `help/api/10-git-repos.md`、`help/api/11-issues.md`、`docs/openapi/*` | 字段说明与取值范围/支持状态 |

## Error Semantics

- 字段类型/取值非法：写前 422，`field` + `error_code=invalid_issue_field`。
- 平台未声明原生映射且显式传值：写前 422，`error_code=unsupported_issue_field`。
- 上游 200 但回读不一致：422，`error_code=issue_field_not_applied`，附 `issue_number`（单据已建，可按号对账）。
- 回读上游不可用：保留创建成功（仅告警），避免把已建单误报失败。

## Tests

- 共享校验/映射/回读比对单元用例。
- 代理建单 payload 与非法值/不支持平台用例。
- 统一入口字段透传用例。
- `issues detail` 回读透出用例。