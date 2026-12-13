# Issue #6615 — PR 生命周期巡检对账只认结构化关联 Issue

## 目标

PR 生命周期巡检（PR-Merge-Monitor）在对账派发/回帖时，关联 Issue 由结构化字段
（`issues`（PR-Issue link）、`inner_issue_nums`、源分支 `issue-N`）与 PR 标题中的
`#N` 决定。PR 正文中的 `#NNN`（含被巡检关闭的旧 PR 号、同号 PR/Issue）一律按纯文本
处理，不参与关联判定。

结构化信号取并集后交唯一性判定：`issues`、`inner_issue_nums`、源分支 `issue-N` 任一
指向不同 Issue 即视为歧义，fail-closed。标题 `#N` 是认可的关联信号：多数 PR 以
`feat: #NNN ...` 命名，且部分平台不返回原生 PR-Issue link；标题引用经 Issue #728
上下文过滤（代码块内不算）后纳入匹配，并排除 PR 自身编号（标题写 `#<本 PR 号>` 不得
关联到同号 Issue）。待合入扫描、交付核验 `delivery_verify` 与 405 回退共用同一解析，
正文引用不构成匹配依据（交付核验的 blast radius 为预期）。

## 范围

- PR 评论 405（已合并/关闭不可评论）回退：先按共享解析取唯一关联 Issue（与待合入
  扫描同口径），只回写该 Issue；PR 详情拉取失败返回 422
  `pr_comment_linked_issue_unresolved`，无关联/多义返回 422 `pr_comment_no_linked_issue`。
- 无关联或多义关联：fail-closed，不向同号 Issue 写评论。
- 同一 PR × Issue 的待合入对账通知幂等，连续巡检只留一条。
- 不改建 PR 时的关闭关系（#6567）、不合入前 QA 门禁（#6585）、不做历史误投清理。

## 验收

- 样本 PR #292（属 #175，正文含 #91/#143/#237）405 回退落 #175，不落 #91。
- 无结构化关联的 PR 关闭后不向任何同号 Issue 派发/留痕。
- 同 PR × Issue 连续巡检 N 轮，Issue 侧新增对账留痕 ≤1。