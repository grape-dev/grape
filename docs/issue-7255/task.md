# Tasks: Issue #7255

- [x] T1 pr_resync：`tip_source` 区分缓存快照与实时/推送 tip，新增 `provider_snapshot_stale` 标注
- [x] T2 pr_resync：`mark_head_unresolved` 标 stale 来源 + 记录值
- [x] T3 git_repo_api：`_provider_branch_tip` 支持跳过缓存回源，`_pull_head_context` 只要来源是缓存就确认实时 tip
- [x] T4 git_repo_api：get_pull / refresh_pull 透传 tip 来源
- [x] T5 event_pipeline：新增 `revalidate_pr_review_anchor` + claim 前二次校验接入
- [x] T6 tests：stale head（缓存快照/实时不可用）与排队期 head 前移两类用例
- [x] T7 tests：回归 #4385 去重窗口
- [x] T10 apply/sha 权威：刷新锚点优先于滞后的 provider 详情作为交付 head；全路径测试断言 env 为新 head
- [x] T8 自审查（5 轴）+ 开源前置增量检查
- [x] T9 建 PR / Issue 评论 / A2A QA