# Plan — Issue #5393 宽屏自适应与纵向高度压缩

## 关键判断
`@media` 全文件 0 处，`.isk-detailpage` 唯一宽度上限为 720px。纵向高度来自卡片/字段行数量，
`.isk-row b` 为 `white-space:nowrap` + `max-width:60%`，**加宽只减少省略、不降低行高**，因此
A 档单独无法达成 ≥30% 纵向降幅，需并行启用 B 档两列栅格。且容器 `.isk` 为 `flex column`，
`.isk-detailpage{margin:0 auto}` 会退化为 fit-content 宽度，仅改 `max-width` 撑不到 1200px，
必须补 `width:100%`。

## 实现（纯 CSS/布局，不改数据流与接口）
1. **A 档宽度**：`.isk-detailpage` 保留 `max-width:720px`，补 `width:100%`（flex 父级下真正撑开）；
   新增 `@media (min-width:1600px){ .isk-detailpage{max-width:min(1200px,92%)} }`。
2. **窄屏零回归**：所有作用于 `.isk-detailpage` 的宽度断点均 ≥1281px，`≤1280px` 命中不到，
   维持 720px；B 档基准 1080px，1600px 档靠后声明覆盖为 1200px。
3. **B 档两列栅格**：详情容器按 `!detailView.is_pr_event` 条件挂 `.isk-detailpage--grid`；
   ≥1281px `display:grid` 两列：
   - 头部/操作区 span 两列；
   - 详情字段卡、任务派发详情卡、SRE 验收结论、节点状态卡、附件卡、流水线卡均为普通栅格项
     → 详情 + 派发、验收 + 节点、附件 + 流水线两两并排，真正压缩纵向高度；
   - 半宽列下放宽 `.isk-row b{max-width:74%}`，补偿列宽变化，长字段省略率不回升。
   - PR 详情分支不带 grid 类，原有块级布局与交互不变（仅随宽度档放宽）。
4. **实测（headless Chromium，1920×1080 / 1440×900 / 1280×800，10 条长字段样本）**：
   - 1920：内容区 720→1200，`scrollHeight` 1733→1190（−31.3%），`.isk-row b` 413→416px，无横向滚动。
   - 1440：内容区 720→1080，`scrollHeight` −31.3%，无横向滚动。
   - 1280：宽度 720、`scrollHeight` 不变（0%），窄屏零回归。

## 测试
- 新增 `tests/js/test_issue_5393_detailpage_wide_layout.js`（源码级断言）：默认 720、A 档
  min(1200px,92%)、`width:100%`、窄屏断点 ≥1281、B 档 1080 两列、档位顺序、PR 分支无栅格、
  并排分组（详情/流水线进入栅格）、栅格内 `.isk-row b` 占比补偿。
- 前端缓存棘轮随源变更重算：`issues-view.js` 88→89；`all-views.css` 131→132 并同步指纹
  （rebase 到 weekly-mys 后在基线 131 上抬档，避免回落）。
- 回归：IssuesView 相关 node 用例、前端构建、eslint、`make lint`、`scripts/check-arch.py`。

## 风险
- 详情字段卡与流水线卡改为半宽列后，超长字段的极端样本仍可能省略；已用 74% b 占比补偿，
  实测 b 可用宽度不小于改前。
- 高度降幅随内容差异波动，已按固定 1920×1080、10 条长字段样本实测达标（−31.3%）。