# Task: Issue #6104

> Target Branch: `weekly-mys`

- [x] T1 新增分流纯函数模块 `qa_review_skill_routing.py`
- [x] T2 入队唯一口 `_enqueue_pipeline_task` 接入分流（skill_id 归零 + 审计留痕）
- [x] T3 新增分流单测与入队 helper 用例
- [x] T4 validator SKILL.md 增加非 skill 产物降级分支
- [x] T5 validator-runbook Step 3.5 降级判定 + 等效机器验证口径
- [x] T6 qa-runbook 固化分流判据
- [x] T7 回归测试 / lint / arch 检查
- [x] T8 QA 复审整改：A2A context 解析 platform_skill、qa 入队补取 PR files、审计落库仅在有效判定时写、skill 目录探测收紧