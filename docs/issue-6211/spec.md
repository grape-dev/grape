# Issue #6211 需求文档（Coding 承接）

## 背景
工作区 `.grape-workspace.json` 的 `branch_delivered` / `branch_delivered_hint` 校验
此前按精确分支名 `feat/issue-<n>` 匹配，无法识别任务书约定的
`feat/issue-<n>-<slug>` 交付分支，也未结合关联 PR head 分支，导致已交付却报
「远端目标分支不存在」假阴性（用户反馈 #27575，QA 复核 Issue #598 实况：
coding 已推 `feat/issue-598-skip-doc` 并开 PR #543）。

## 目标
交付状态判定改为双口径，任一命中即已交付；两种口径均不命中才报未交付。

1. 前缀匹配：远端分支满足 `feat/issue-<n>`，边界取「完全相等」或「紧跟 `-`」，
   避免 `feat/issue-1` 误配 `feat/issue-10`；
2. 关联 PR head：Issue 的关联 PR head 分支满足同一交付约定时判已交付；
   PR 缺失/不可核实回退口径 1。

## 范围
- 修改 `src/domains/runtime/engine/repogit.py` 的交付分支探测逻辑；
- 补充覆盖上述场景的测试。
- 不在范围：分支命名规范、交付分支推送/PR 创建流程、工作区其它字段。

## 验收标准
- [x] 远端存在 `feat/issue-<n>-<slug>` 判已交付，不再报「远端目标分支不存在」；
- [x] 关联 PR head 满足交付约定判已交付；
- [x] 双口径均不命中才输出「未交付」提示；
- [x] 相邻编号不误配；
- [x] 补充测试；现有测试通过。