# Task: Issue #5454

- [x] 新增失败话术单点模块 `failure_phrasing`（原因分类 + 双通道 + 范围开关 + 等待载荷）
- [x] 修复 kind 大小写码表与只读/权限判定优先级（复审 Standards 3）
- [x] `failure_attribution` 接入三段式；显式结构化失败含未归类兜底，通用 errors 未归类保留技术摘要
- [x] `issues_center.declare_issue_awaiting_input` 作为等待态唯一实现（会话 id + 卡片通知），路由共用
- [x] `direct_executor` 失败收口接线：双通道渲染 + 三类拒绝落 `awaiting_input`
- [x] 统一 prompt 契约：所有流水线技能只声明对象/原因/动作，不自写文案
- [x] 用户回复复用既有 `awaiting_input → processing` 恢复分支（无需重建单）
- [x] 剔除 `timeout_error_text` 越界的取整改动（复审 Standards 4）
- [x] 复审 Standards 1：只有真正结构化失败（tool/path/code/reason）走三段式，通用未归类技术失败保留 #494 摘要
- [x] 复审 Standards 2：用户侧/日志侧独立副本，日志保留原始摘要，用户侧保留显式拟改内容摘要
- [x] 复审 Standards 3/4/5：文本侧 403 不误判、用户摘要脱敏内部路径、路由删除未用 import
- [x] 复审 Spec 1：worker/complete_task 失败收口接入统一话术与等待确认
- [x] 复审 Spec 2：event_pipeline 恢复分支消费用户所选分支（①②/选项），测试走真实恢复函数
- [x] 单测覆盖三类原因 + 未归类兜底 + 结构化门槛 + 双通道/脱敏 + 跨技能一致性 + 范围开关 + 等待/恢复端到端
- [ ] PR 更新并在 PR 评论告知、A2A 交 QA 复审