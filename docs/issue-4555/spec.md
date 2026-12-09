# Issue #4555 需求文档：任务附件物化到本地工作目录

- 权威 Spec：grape-dev/grape#2123（P2/spec-ready，后台反馈 id 4721）
- 目标基线：weekly-mys
- 关联：Issue #1996（附件 `expires_at` 同源）、#2074/#4545（worktree 目录冲突）

## 背景

任务派发只在 prompt 中注入附件文件名/签名 URL，附件实体从未写入任务工作目录；
prompt 可能出现 `{issue_workdir}/...` 死路径，agent 只能回退解析 Issue「## 附件」
评论里的 OBS 签名 URL 再下载，多耗一轮并受链接有效期/网络可用性制约。

## 目标

1. 派发 payload 增加 `attachments`（复用 `_attach_list`，补 `expires_at`）。
2. worker `_execute_task` 与 direct `_materialize_direct_workdir` 复用统一物化实现，
   原子落盘到 `{ws}/attachments/` 并注入 `{{ATTACHMENTS_DIR}}`。
3. prompt 角色分级：`coding`/`issue` 引用本地路径；`vod` 保留 URL + 下载指引。
4. prompt 构建后做引用路径存在性自检，缺失一律改写签名 URL + 标注降级原因，
   输出 warn 日志与缺失清单；无附件任务不产生空 `## User Attachments` 段。
5. 元数据口径统一补 `expires_at`，URL 兜底文案带过期时间。
6. 落盘时机在 worktree 初始化之后、prompt 最终注入之前。

## 验收标准

- [x] 带非图片附件：`{issue_workdir}/attachments/{filename}` 存在，可直接 read。
- [x] 物化失败（下载失败/超限/无权限）：prompt 无死路径，改为带 `expires_at` 的签名 URL。
- [x] 路径自检缺失时输出缺失清单；无附件不产生空附件段。
- [x] OBS 与本地双存储在单测中覆盖（mock storage，不连真实 OBS）。
- [x] 既有 `_attach_list` 与 prompt 注入相关测试全绿。