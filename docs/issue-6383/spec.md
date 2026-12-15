# Spec: Issue #6383 — pulls update 会话 token 权限口径对齐

> Issue: #6383 | Target Branch: `arch-weekly-11-yaw` | 来源: Issue 评论 208117036 (Spec v2)

## 背景

`grape git-repo pulls update`（PATCH `/api/git-repo/{owner}/{repo}/pulls/{n}`）的契约/help 把
`title`/`body`/`state`/`labels`/`allow_cross_issue` 一律列成可写字段，而运行时的会话 token
（tk_）写面由端点内白名单裁决：字段越界、PR 不属本任务、`state` 等治理字段都会拒绝。
文档只说「session (tk_) only」，不说「tk_ 能写哪些字段」，于是 agent 只能按字段表猜——
一旦猜错就撞 403/409，把「改 PR 描述」这类本可自助的动作推给人工。

#6025 已把 tk_ 的 `pulls update` 受限写通道（`title`/`body`/`labels` + 本链 PR 绑定）落地，
本 Issue 收口它遗留的口径问题（并按本 Issue 权威 Spec v2 把 `labels` 收回用户级）：

1. 契约/help 没有声明 tk_ 的可写字段面，与被端点裁决的字段表（`_AGENT_PR_UPDATABLE_FIELDS`）
   是两份事实——正是「文档允许、运行拒绝」的成因；
2. `allow_cross_issue` 被当作可携带的「控制位」，agent 传 `true` 即可绕过本链 PR 绑定，
   改写其他任务的 PR 标题/正文（`release_guard` 的跨单授权只要求目标 Issue 存在）；
3. 既未声明关联 Issue、台账里也没有来源任务的 PR（外部/历史 PR）对任意 tk_ 可写；
4. 越权拒绝的错误码分散在 `session_token_scope_limited` 与 `takeover_governance_denied`
   两处，调用方无法用单一键判定「会话凭据越出动作 scope」。

## 目标

- 本任务 PR：tk_ 的 `body`-only / `title`-only PATCH 成功，coding 可无人干预更正 PR 描述。
- 非本任务 PR、`state`、`allow_cross_issue`：tk_ 仍拒绝，且拒绝可被程序识别。
- `pulls update` 的 help/契约字段面**由端点裁决用的同一份字段表派生**，并有用例守着不漂移。
- 403 统一为稳定错误码 `session_token_scope_denied`，带所需凭据与降级路径。

## 非目标

- 不放开 `state`（关闭/重开）与 `allow_cross_issue`（跨单写）的会话写权限。
- 不放开非本任务 PR 的任何写权限。
- 不改动 PR 创建、评论、Issue 元数据等既有 tk_ 权限；不改 `release_guard` 的 409 语义。

## 设计

| 决策 | 选择 | 理由 |
|------|------|------|
| 字段面事实源 | `_AGENT_PR_UPDATABLE_FIELDS` 一处；契约 description 与 `x-session-token-write-fields` 扩展由它生成 | help 从契约渲染，契约从字段表生成 → 两处不再各写一份 |
| `labels` 是否随 `title`/`body` 放开 | 不放开（遵 Spec v2 Out of Scope，仍属用户级） | #6025 曾把 labels 列入会话写面，但本 Issue 的权威 Spec v2 明确「仅 title/body」，越界即 403 |
| `allow_cross_issue` | 会话通道显式 403 | 它是同仓跨单的显式旁路，保留等于把「仅本任务 PR」的边界交给调用方自证 |
| PR 归属判定 | 关联 Issue 含本任务 Issue **或** 台账 `origin_task == 本会话` **或** head 分支 = `feat/issue-{n}` | 三种信号任一是「本任务 PR」；只用关联 Issue 会漏掉未写关联的 PR，只用台账会漏掉建 PR 入账失败 |
| 无法确定任务 Issue 时 | 跳过归属判定（fail-open，与 #2225 一致） | 无 Issue 上下文的会话（chat 等）本就无的放矢，不因缺上下文阻断 |
| 错误码 | 统一 `session_token_scope_denied`（`auth_caps` 单点常量） | 单一键判定；`takeover_governance_denied` 保留为路由级 code，`reason` 归一到同一值 |
| 上游详情读取失败 | 跳过归属判定（fail-open，记告警） | 与 `_fetch_pull_detail` 既有 fail-open 语义一致；写请求本身随后会因上游不可用失败 |

### 运行时判定顺序（agent 路径）

1. 字段白名单：`state` → 403；`allow_cross_issue` → 403；白名单外字段 → 403（均为统一码）。
2. `_release_guard_reject`：PR 声明的主语 Issue 与本任务不一致 → 既有 409 `ISSUE_ASSERT_MISMATCH`。
3. PR 归属：三条信号都不成立 → 403（不发起上游 PATCH）。
4. PATCH 落上游。

## 验收标准

- [x] 本任务 PR：tk_ `{"body": ...}` / `{"title": ...}` PATCH 成功，字段逐字节透传。
- [x] 非本任务 PR（关联他号 / 台账来源他任务 / 无归属信号）：tk_ 403，零上游写。
- [x] `state`、`allow_cross_issue`、白名单外字段：tk_ 403，`error_code = session_token_scope_denied`。
- [x] 403 带 `required_credential=user_level` 与可执行 `next_step`。
- [x] `pulls update` 契约 description 与 `x-session-token-write-fields` 由字段表派生，用例断言与运行时字段表一致。
- [x] tko_ 仍不能 PATCH PR；用户级凭据（JWT/API key）改 `state` 不受影响。
- [x] `tests/api`、`tests/runtime` 相关用例通过。