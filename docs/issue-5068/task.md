# Task: Issue #5068

- [x] transient_retry 增加 network error / task_start 重试耗尽等瞬时特征
- [x] 指数退避支持初始间隔 / 最大间隔 / 总预算配置
- [x] 预算或次数耗尽写结构化 TRANSIENT_RETRY_EXHAUSTED（retryable + 建议动作）
- [x] failure_info 新增 error_class / retryable / suggested_action / action_label
- [x] fail_task / complete_task / direct_executor 透传失败分类
- [x] 前端失败卡片可按 retryable 展示「重新派发」引导，旧事件降级
- [x] zh/en 文案同步
- [x] 新增抖动重试 / 预算降级 / 前端引导测试
- [x] 回归既有 transient_retry / failure_info 测试与 lint