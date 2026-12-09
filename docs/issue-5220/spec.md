# Spec: Issue #5220 — A2A 派发 coding 前「同技能 + 同根因」在途复核

## Objective

在 issue 侧 A2A 派发 coding 之前，新增「同技能 + 同根因」在途复核：查询目标仓库近时间窗（默认 3600s）
新建的 open PR 与未合并兄弟 Issue。命中同根因时按重复归并，仅保留一条开发链；边界不明确时仅标注
潜在关联 Issue，不强制合并；候选查询失败按 fail-open 放行。

## Background

Issue #4270（反馈 402）与 #4278（反馈 410）同为 coding-cli 注入基址 301/HTML 排障需求，几乎同时被派发
coding，PR #1997 在 Spec 落定后 1 分钟内新建，后到链被迫按同段竞争延后，浪费一轮开发资源并抬高同源
重复交付/冲突概率。既有 `a2a_dispatch_guard` 仅按「同 Issue + 同场景 + 同目标 agent」去重，派发入口缺
跨 Issue 的同技能同根因复核。

## Scope

- In：coding 派发前的同技能同根因在途复核（open PR + 未合并兄弟 Issue）；
  命中同根因 → 归并（返回 skipped 并写 `event_skipped` 留痕）；
  边界不明确 → 事件 payload 标注 `potential_related_issues` + Issue 评论标注，正常派发；
  候选查询失败/超时 → fail-open 放行；时间窗与关键词阈值可配置。
- Out：不改写 Issue 原始描述；不跨仓库语义去重；不替代既有同 Issue 幂等/风暴去重；
  不自动合并 PR / 自动关闭人工 Issue。

## Acceptance Criteria

- [x] 派发 coding 前存在同技能同根因在途复核，覆盖近时间窗 open PR 与未合并兄弟 Issue
- [x] 命中且根因明确时归并，仅保留一条开发链（skipped + 审计留痕）
- [x] 边界不明确时不强制合并，仅标注潜在关联 Issue
- [x] 查询失败/超时 fail-open 放行，不阻断正常派发
- [x] 时间窗（`A2A_ROOT_CAUSE_WINDOW_SECONDS`）与阈值（`A2A_ROOT_CAUSE_KEYWORD_THRESHOLD`）可配置
- [x] 新增测试覆盖命中归并/边界标注/fail-open/时间窗与阈值

## Config

| 配置项 | 默认 | 说明 |
|--------|------|------|
| `A2A_ROOT_CAUSE_REVIEW` | `1` | 总开关（0/false/off/no 关闭） |
| `A2A_ROOT_CAUSE_WINDOW_SECONDS` | `3600` | 在途复核时间窗 |
| `A2A_ROOT_CAUSE_KEYWORD_THRESHOLD` | `2` | 同根因关键词重合阈值 |