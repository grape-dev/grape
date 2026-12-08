# Issue #4992 需求文档：labels 写 403 可归因（服务端二分原因码）

> 基线分支：`arch-weekly-11-yaw`；需求来源：Issue #4992 的 `[Issue Agent] 📋 Spec Document v2`。

## 背景

会话级 `tk_` token 对 labels 写（`labels create` / `issues update` 带 labels）返回裸上游文案
`HTTP 403 CH.00000403 apig token has not permission`；同一 PATCH 去掉 labels 后（body/assignee/
milestone_id）成功。调用方无法判断「凭据类型不支持该端点」还是「身份无仓库写权限」，只能盲试。

## 目标

1. labels 写 403 时 `detail.error_code` 可程序化区分两类原因，并附可行动提示；
2. 非 labels 写 403 语义不变（`TOKEN_PERMISSION_INSUFFICIENT`，#4351 契约）；
3. 上游状态码、`detail.code`、上游 message 原样透传（#549/#558 契约）；唯一例外是
   `REPO_WRITE_PERMISSION_REQUIRED` 分支在上游原文尾部追加可行动提示（原文仍在 message 内）；
4. 仓内 API 文档（`docs/openapi/10-git-repos.md`）同步两个新原因码；
5. 跨仓 issue-cli 技能文档由 `grape-dev/grape-skills#12182` 承接（本仓不改 `skills/`）。

## 原因码口径

| 场景 | `error_code` | `message` |
|------|--------------|-----------|
| labels 写＋上游文案含 apig/token 通道类（如 `apig token has not permission`） | `CREDENTIAL_TYPE_UNSUPPORTED` | 上游原文透传 |
| labels 写＋其它权限拒绝类（permission/forbidden/denied/权限…） | `REPO_WRITE_PERMISSION_REQUIRED` | 上游原文＋维护者授权/转人工提示 |
| labels 写＋文案未命中上述两类 | `TOKEN_PERMISSION_INSUFFICIENT` | 上游原文（分类不比现状更差） |
| 非 labels 写 403 / 任一 401 | `TOKEN_PERMISSION_INSUFFICIENT` | 上游原文（#4351 不变） |

## 验收

- `POST /labels`、`PATCH /issues/{n}`（payload labels 非空）403 可区分两个新原因码，后者带可行动提示；
- 非 labels 403 仍为 `TOKEN_PERMISSION_INSUFFICIENT`，`detail.code`/message 透传不回归；
- 去掉 labels 的同一 PATCH（body/assignee/milestone_id）仍成功；
- 现有测试全过 + 新增用例覆盖分类与回落。

## 范围外

#4857（标签存在性 422 / `reason` / 无标签降级）、#4927、#4987；
权限模型本身（是否给无维护者 tk_ 授予 labels 写权限）。

> 补充（复审 Optional）：`PATCH /pulls/{n}` 的 labels 写分支**已纳入**本单判据（GitCode/Gitee/GitLab
> 的 PR 标签通道），与 `POST /labels`、`PATCH /issues/{n}` 同口径二分；GitHub 的 PR 标签走
> `PATCH /issues/{n}`，由 issues 判据天然覆盖。