# Spec — Issue #5393 需求详情页内容区固定 720px，宽屏留白过半、纵向拉长

> 完整 Spec 由 Issue Agent 发布于 Issue #5393 评论（[issue agent] 📋 Spec Document），本文为落地摘录。
> 目标分支：weekly-mys

## Objective
需求中心全屏需求详情页 `.isk-detailpage` 在宽屏随视口自适应放宽，窄屏维持现状；压缩单列纵向拉长，提升结构化字段可读性。

## Scope
- In：`src/api/frontend/app/src/views/IssuesView.vue`
  - A 档（必做）：`.isk-detailpage` 默认 `max-width:720px`，`@media (min-width:1600px)` 放宽到 `min(1200px,92%)`。
  - B 档（条件启用）：A 档纵向高度未达 ≥30% 降幅时，宽屏启用两列栅格，任务派发详情与 SRE 验收结论并排。
  - PR 详情分支（同容器 `detailView.is_pr_event`）回归。
- Out：统一页面宽度令牌（C 档，另行立项）、其他页面宽度改造、接口/数据模型/字段内容变更。

## Acceptance Criteria
- 1920×1080 内容区宽度 ≥1200px，无横向滚动条。
- ≤1280px 视口内容区宽度维持 720px，与当前一致，无溢出；移动端断点交互不变。
- 同一需求详情页纵向高度相对当前减少 ≥30%（`scrollHeight` 口径，A 档未达标则 B 档复测）。
- 10 条长字段需求 `.isk-row b` 省略号出现比例较当前下降。
- PR 详情分支与移动端断点原有交互回归无变化。
- 前端构建、lint、现有测试通过。