# Task: Issue #5416 拆解

- [x] 读取 Spec v2 与 VOD/issue 承接结论，确认目标分支 weekly-mys
- [x] 新增 `src/domains/runtime/review_materials.py`（四类素材聚合 / 缺失提示 / 来源标注 / 报告渲染）
- [x] 新增 `POST /api/git-repo/{owner}/{repo}/review-materials`（PR 评论 + 事件 detail 双路）
- [x] 新增纯函数回归测试（双路拉取 / 兜底提示 / 来源标注 / 无 PR 回归）
- [x] 新增入口接线回归测试（双路拉取 / 兜底提示 / 来源标注 / 无 PR 行为不变）
- [x] 更新 OpenAPI 契约登记、文档与基线
- [x] 自审查（5 轴 + 开源前置增量检查）
- [ ] 建 PR（base=weekly-mys）+ Issue 评论告知 + A2A QA
- [ ] `grape tasks complete` 收尾