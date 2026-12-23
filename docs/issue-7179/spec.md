# Spec：Issue #7179 — a2a_event 派发幂等闸（(repo, pr, head_sha) 级）

## 目标
为 a2a_event 派发轮建立与 issue_comment 轮等价的幂等闸：同一 review 诉求并发到达
多个副本时只落地一次执行，报告侧再无重复发布。

## 现状
- 去重闸只覆盖 issue_comment 轮的 `(repo_key, issue_id, comment_id)`；a2a_event 轮
  没有 `(repo, pr, head_sha)` 键。
- 实证：PR #210 复审的同一 a2a_event 在 45 秒内派发到两个 QA 副本，产出内容重复的
  评论 210942050 / 210942096，只能人工清理。

## 期望行为
1. 幂等键：`(repo_key, pr_number, head_sha)`；无 head 的事件回落事件 `seq`。
2. 派发前判重并登记在途：命中在途/已终态返回已存在 seq 或标记 skipped，不新建可执行事件。
3. 键写入事件 payload 并登记台账，可按键查询（不依赖进程内缓存）。
4. 键登记与事件落库同事务（同一 db_lock + 唯一约束），避免「判重通过但登记失败」空窗。
5. 报告发布侧兜底：同一幂等键的报告按 marker 单槽合并，并发发布只保留一条评论。

## 验收标准
- [ ] 同一 `(repo, pr, head_sha)` 的 a2a_event 并发到达时，仅一个副本实际执行并发布报告。
- [ ] 重复事件命中幂等闸后返回已存在 seq / skipped，不产生第二个可执行事件。
- [ ] 事件表/台账可按幂等键查询在途事件，并发副本判重一致。
- [ ] 报告发布侧 marker 合并生效：并发两副本同时发布只落地一条评论。
- [ ] 无 head_sha 的事件走 seq 键，行为不回退。

## 非目标
- 不改动既有 `a2afp:` / `prrev:` / `cmtdisp:` / `pr_note` 闸门的键语义。
- 不改动 PR 审查结论判定规则；历史事件不做回填。

## 关联
#7178（next_hop 与 a2a handoff 并发缺 supersede）、#7083（PR 审查去重账本）、
#7094（db_lock 争用下 append_event 丢弃）。supersede 语义与上述修复口径对齐。