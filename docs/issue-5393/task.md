# Task — Issue #5393

- [x] T1 A 档宽度：IssuesView.vue `.isk-detailpage` 保留 720px，补 `width:100%`，新增 `@media(min-width:1600px){max-width:min(1200px,92%)}`
- [x] T2 窄屏零回归：`.isk-detailpage` 宽度断点全部 ≥1281px，≤1280px 维持 720px
- [x] T3 B 档栅格：≥1281px 以 1080px 为基准两列，详情字段/派发/验收/节点/附件/流水线两两并排；半宽列放宽 `.isk-row b` 占比
- [x] T4 PR 分支回归：容器按 `!detailView.is_pr_event` 条件挂 grid 类，PR 详情不启用栅格
- [x] T5 测试：新增 `tests/js/test_issue_5393_detailpage_wide_layout.js`（10 例通过，含 width:100% 与并排分组断言）
- [x] T6 缓存棘轮：rebase 到 weekly-mys 后 issues-view.js 88→89；all-views.css 131→132 同步指纹
- [x] T7 门禁：前端 build / eslint / `make lint` / `check-arch.py` / 相关 ratchet 测试通过
- [x] T8 AC 实测：headless Chromium 1920×1080 内容区 1200px、scrollHeight −31.3%；1280×800 维持 720px 零回归