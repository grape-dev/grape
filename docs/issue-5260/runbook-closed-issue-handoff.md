# Runbook：coding → qa 在 Issue 已被自动关闭时的交办降级路径

> 适用：PR 合并 auto_close 了 Issue，coding 完成修复后需通知 QA 复审。
> 接口：`POST /api/a2a`（`grape a2a handoff`），Issue #5260。

## 1. 优先：显式后续语义交办（口径 A）
在 `payload.context` 明确写明后续语义，再发起交办：

```bash
grape a2a handoff --json '{
  "agent": "qa",
  "payload": {
    "repository": "<owner/repo>",
    "issue_number": "<N>",
    "pr_number": "<PR>",
    "context": "后续复审：PR #<PR> 已按审查意见完成修改，请重新审查。"
  }
}'
```

命中标记（大小写不敏感）：followup / follow-up / post-merge / after merge / reopen /
re-review / 复审 / 复核 / 重新审查 / 后续交办 / 后续 PR / 链式。

也可用 `force=true` 强制派发（知悉 Issue 已关闭仍要交办）：

```bash
grape a2a handoff --json '{"agent":"qa","force":true,"payload":{ ... }}'
```

放行后服务端会把 Issue 从 `completed(issue_closed)`/`pending_review` 拉回 `processing`，
并豁免终态守卫，后续 QA 事件正常流转。

## 2. 收到结构化拒绝（口径 B）怎么办
响应 `skipped=issue_closed` 且带 `detail.alternatives`，按需择一：

| kind | 动作 | 命令来源 |
|------|------|----------|
| `followup` | 在 context 写后续语义后重试 | `detail.alternatives[].command` |
| `force` | `force=true` 强制派发 | 同上 |
| `reopen` | 先重新打开 Issue | `grape git-repo issues update --owner <owner> --repo <repo> --number <N> --json '{"state":"open"}'` |
| `pr_level` | 改用 PR 级事件交办（PR 评论触发订阅链路） | `grape git-repo pulls comments create …` |

> `issue_closed` 保持历史跳过码与 HTTP 200；直接重试同一请求不会成功，
> 必须携带后续语义 / force / 先 reopen / 改走 PR 级入口。

## 3. 自检
- `handoff_result=ok` 且 `seq>0` = 已派发；`handoff_result=rejected` = 被门禁拦截，读 `detail.alternatives`。
- 审计：`event_skipped(reason=issue_closed)` 的 detail 会带 `followup=<来源>`（放行）或不带（拒绝）。
