# Issue #5214 — chat agent 文件附件（.xlsx）上传

> 目标分支：`weekly-mys`。来源：用户反馈 21248（原 #1695 resolved 但能力未实现，缺陷复发）。

## 目标
为 chat agent 增加文件附件上传能力（至少 `.xlsx`）：服务端契约字段 + 上传/读取端点 + 存储与 xlsx 解析注入 prompt，前端 ChatView 入口与预览发送，UI/文档支持矩阵，feedback resolved 与关联 Issue 终态联动。

## 范围
**In**：`ChatMessage.file_data`（保留 image/video）；`/send`、`/send/stream`、`/submit`、`/send/async`、`_enqueue_chat` 透传与 prompt 注入；`data/chat_files/<conv_id>/` 落盘 + `GET /api/chat/file/{conv_id}/{filename}`；xlsx 解析；ChatView 文件选择/预览/移除/发送与限额词条；help 支持矩阵；feedback resolved 前置校验 Issue 终态。

**Out**：IM 渠道独立文件适配、文件版本管理/在线预览、非 xlsx 二进制深度解析。

## 附件支持矩阵
| 类型 | 扩展名 | 单条上限 | 数量上限 |
|------|-------|---------|---------|
| 图片 | png/jpg/jpeg | 5MB | 9 |
| 视频 | 浏览器支持格式 | 50MB | 1 |
| 文件 | .xlsx/.xlsm/.csv/.txt/.md/.json | 5MB | 5 |

## 验收标准
- [ ] chat 界面可上传 `.xlsx` 并随消息发送成功
- [ ] `ChatMessage`/契约含文件字段，且有上传/读取端点
- [ ] 文件落盘且 xlsx 内容注入 prompt；解析失败返回结构化错误
- [ ] UI/文档明确支持类型、入口与限制
- [ ] feedback `resolved` 与关联 Issue 终态一致（非终态拒绝）
- [ ] 现有测试通过，新增测试覆盖上传/解析/feedback 联动