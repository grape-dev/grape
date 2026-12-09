# Spec: Issue #5454 — 工具失败话术统一三段式 + 提问即进入等待确认

> 目标分支：`weekly-mys`。与 #5453 同批推进，共用 `awaiting_input` 唯一等待态。

## Objective

把任意技能、任意工具失败时的**用户可见话术**统一为「对象 → 原因 → 动作」三段式，
并让「需要用户判断」的失败进入等待确认，而不是把工具拒绝推断成用户否决后直接收尾。

## 边界（不得更改）

1. 等待态复用既有 `awaiting_input`，不新增状态枚举。
2. 话术生成单点化：技能只声明「对象 + 原因枚举 + 可选动作」，不各自拼文案。
3. 双通道：用户侧精简、日志侧完整；工具名/原始错误码/内部路径只在日志侧。
4. 作用范围默认仅流水线（`pipeline`）；chat/autopilot 保持原有风格。
5. 与 #5453 共用 `awaiting_input` 为唯一等待态事实源。
6. 不改工具权限模型，不与 #3573/#3565/#3460/#3410 合并。

## 原因归一与固定动作映射

| 原因（用户可见） | 判定来源 | 建议动作（≥2，固定） |
|---|---|---|
| 该位置是只读副本/受保护路径 | EROFS/read-only/protected | 授权改源文件并提交 PR / 仅输出建议由你手工提交 |
| 当前权限不足 | 403/EACCES/EPERM/permission denied | 说明所需授权级别并等待授权 / 仅输出补丁由你提交 |
| 触发了安全策略 | 策略守卫/security policy | 给出可读策略名与等价替代做法后重试 / 改为仅输出建议 |
| 未能归类 | 其他失败 | 通用三段式兜底：重试 / 仅输出建议（不猜意图） |

## 用户话术模板

```
想修改 <相对路径>:<行号>（<拟改内容一行摘要>），但<原因三类之一，人类可读>。
需要你选：① <动作1>；② <动作2>。
在收到选择前我不会继续；这是需要你确认的判断项，不代表你已否决方案。
```

## 实现落点

- `src/domains/runtime/agents/failure_phrasing.py`：原因分类器（kind 大小写归一、
  只读先于权限判定）、双通道渲染、范围开关、等待确认问题生成。
- `src/domains/runtime/agents/failure_attribution.py`：失败摘要出口接入三段式；
  显式声明的结构化失败（含未归类）走三段式兜底，仅从通用 errors 推导且未归类时
  保留原技术摘要（兼容 #494 超时归因）。
- `src/domains/runtime/issues_center.py`：`declare_issue_awaiting_input` 是等待态
  迁移**唯一实现**（补齐 `conversation_id` 并复用既有卡片通知），路由
  `POST /api/issues/{id}/awaiting-input` 与流水线失败收口共用，不新增状态。
- `src/domains/runtime/engine/direct_executor.py`：失败收口构造结构化 payload →
  用户侧三段式 / 日志侧 render_log 双通道（两侧独立副本，日志始终保留原始摘要）；
  三类拒绝真实落 `awaiting_input`。仅真正结构化（tool/path/code/reason）的失败走
  三段式，通用未归类技术失败保留原摘要（兼容 #494）。
- `src/domains/runtime/engine/service.py`：远程 worker `complete_task()` 失败收口
  接入同一失败话术与 `awaiting_input` 落点，与 direct 路径同口径。
- `src/kernel/prompt_builder.py`：所有流水线技能（vo/issue/coding/qa/sre）共用
  「只声明对象/原因/动作、不自写文案、日志侧保留技术细节」的统一契约。
- 用户回复后的继续：`event_pipeline` 恢复分支解析用户所选分支（①②/选项1/2 等）
  并随事件上下文传递，复用既有 `awaiting_input → processing`（`_resume_issue_waiting`），
  无需重新建单。
- 技能正文源文件位于独立 `grape-skills` 仓库，本仓以统一 prompt 契约 + 服务端
  单点渲染落地，避免跨仓改动分叉。

## 验收标准

- [x] 写只读路径失败的用户话术含目标文件与行号、三类原因之一、≥2 个动作；
- [x] 用户侧不含工具名与原始错误码（词表/快照断言）；
- [x] 同一失败跨技能话术一致（同 payload 不同工具名快照相等）；
- [x] 需要判断的失败可生成 `awaiting_input` 载荷并落既有状态且不自行收尾；
- [x] 用户回复后复用既有恢复分支按所选分支继续（端到端断言）；
- [x] 日志侧保留工具名/原始错误码/原始路径/原始报错（回归断言）；
- [x] chat/autopilot 范围关闭新话术，保持原风格；
- [x] 现有测试通过，新增覆盖三类原因 + 未归类兜底 + 等待/恢复链路。