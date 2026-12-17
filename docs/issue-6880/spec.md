# Spec：Issue #6880 — PR 评论 note hook 事件分发缺陷（自激/双事件/误归/merged 无分支）

## Objective
- 修正 PR 评论 note hook 的事件分发层：bot 自身自动评论不再触发新一轮审查；同一 note 的双事件只锚定一次；
  `pull_request_merged` 只按显式/结构化关联归因并校验 Issue 存在，此外补齐 issue 侧 merged 处置分支。
- 成功标准：带 `<!-- grape-auto-comment -->` 的 bot 回执后同 head 零新派发；同一 note 只一次审查；
  PR body 中提到的编号不再产生归因；issue agent 收到 merged 时有确定的核验项与结论落点。

## Scope
### In Scope
- `note_hook_pr` 在 PR 订阅预匹配之前识别自派发（标记 / bot 账号 / Agent 前缀 / 出站台账）并抑制。
- 同一 note 的 `pull_request_updated`（无 note id）与 `note_hook_pr`（带 note id）按
  `(repo, pr, head_sha, note_id, agent)` 幂等折叠；不同 note 不互相判重。
- `pull_request_merged` 归因优先 closing/linked 显式关联 + 自动关闭登记，空时退回分支/标题结构化字段；
  禁止使用 PR body 正文与载荷 `issues` 交叉引用列表；候选逐个校验 Issue 存在，无关联则不派发、仅留证。
- issue 侧 merged 处置分支：注入 merged_by / merged_at / 落点 sha / 是否快进与结论落点（PR 或 Issue），
  覆盖 `issues/<issue>/pr-<pr>/<agent>` 工作区形态。

### Out of Scope
- 不改动 PR 审查结论判定规则（qa 侧技能）；不重构 webhook 验签/重投机制。

## Acceptance Criteria
- [ ] PR 出现含 marker 的 bot 自动评论后，同 head 不再产生新审查派发。
- [ ] 同一 note 只触发一次审查，`pull_request_updated` 与 `note_hook_pr` 不重复锚定同 head。
- [ ] PR body 含「PR #N」文本时，merged 事件不再归到同号 Issue；不存在的 Issue 编号不被使用。
- [ ] issue 侧对 `pull_request_merged` 有明确处置分支（核验项 + 结论落点），PR 维度工作区可处理。
- [ ] 相关既有测试通过，新增回归用例覆盖四项缺陷。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 自激判据过宽误杀人工评论 | Med | 仅对 bot 账号 / 精确 marker / Agent 前缀 / 台账精确 id 生效 |
| merged 收紧误杀正文式关联 | Med | 保留分支 `issue-N` 与标题 `#N` 结构化关联，并校验 Issue 存在 |
| 幂等键改变造成一次额外派发 | Low | 新键命名空间 `grape_t_pr_note_dispatch`，只折叠同 note 双事件 |