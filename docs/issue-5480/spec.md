# Spec: Issue #5480 — issue_comment 评论对象 id 语义去重 / 串行化

## 背景
同一 Issue 的评论事件被平台以不同 delivery / 不同 seq 多次投递时，QA 节点被并行派发多次，
产生多条内容高度重复的回帖（反馈 seq 164801/164805/164811/164824，回帖
206777007/206777245/206777497/206777561）。

## 目标
在 `issue_comment` 事件进入任务派发前，以「repo_key + issue_number + 平台评论对象 id +
目标 agent」为幂等键做语义去重；评论对象 id 缺失时回退正文 sha256。重复命中写
`event_skipped(reason=duplicate_comment_dispatch)` 并跳过；failed/cancelled/timeout 允许
立即重派；同 Issue 同 agent 评论事件由 Issue 级会话串行兜底。

## 范围
- In scope：issue_comment 派发前语义幂等闸门、正文 sha256 回退、失败态可重派、并发重投测试。
- Out of scope：QA 回帖文案/审查逻辑、非评论事件、跨仓库调度改造。

## 验收
- [ ] 同一评论重复投递（seq/delivery 不同）只派发一个 QA 任务、只产生一条回帖
- [ ] 重复命中写 `event_skipped(reason=duplicate_comment_dispatch)`
- [ ] 不同评论 id 互不影响，各自正常触发一次
- [ ] failed/cancelled/timeout 后可立即重派；窗口过期可合法新一轮派发
- [ ] 评论对象 id 缺失时回退正文 sha256（复用 webhook_inbox 摘要口径）
- [ ] 并发同评论同 agent 仅一路派发成功
- [ ] 现有幂等/派发测试通过