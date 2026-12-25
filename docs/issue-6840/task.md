# Issue #6840 任务拆解

> 敏感信息声明：本文档不含任何真实 IP / 域名 / 密码 / 账号 / token（全部 `<xxx>` 占位符）

- [x] 读取 Spec 与现状代码，确认发送入口顺序与 clarify 现有通路。
- [x] 抽取 `clarify_reply_core`，`clarify_issue` 与 chat 会话回复共用。
- [x] 新增 `_resolve_chat_dispatch_target`，四处发送入口前置预检。
- [x] 新增 `_task_conversation_clarify`，task 会话回复等价 clarify。
- [x] `_enqueue_chat` 与各远端分支捕获 enqueue 异常/空 tid，写 error 终态。
- [x] 前端处理 `status=clarified` 与引擎错误引导，补 zh/en 文案。
- [x] 新增回归测试：不可派发不落 running 轮次、派发失败秒级 error、会话澄清续跑。
- [x] 自审查 + 开源前置增量检查。
- [ ] 建 PR 并通知 QA。