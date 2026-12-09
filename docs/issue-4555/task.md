# Issue #4555 任务拆解

- [x] `_attach_list` 补 `expires_at` / `storage_key` / `local_path`
- [x] `agent_tasks.attachments` 列 + 迁移 `202612090002` 登记
- [x] `enqueue_task` 采集并落库附件清单
- [x] 新增 `attachment_materialize`（原子落盘 + 超限/失败降级 + 路径自检）
- [x] worker `_execute_task_impl` 接入物化与占位符替换
- [x] direct `_materialize_direct_workdir` 接入物化与占位符替换
- [x] `local_claimer._rebuild_evt_from_task` 恢复附件清单
- [x] prompt 角色分级：coding/issue 本地路径、vod URL+过期时间
- [x] worker/direct 清理 attachments 目录
- [x] 单测：OBS/本地双存储、URL 降级、超限、路径自检、prompt 分级、派发透传
- [x] 回归：既有附件 prompt / URL 一致性 / 迁移守卫用例