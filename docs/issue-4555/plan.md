# Issue #4555 方案设计

## 改动点

1. **附件元数据（`src/domains/runtime/issues_center.py`）**
   - `_attach_list` 增补 `expires_at` / `storage_key` / `local_path`；
   - OBS URL 计算过期时刻（`_attach_expires_at`），本地永久链接为空串。
2. **派发 payload（`schema_ddl` + migration + `service.enqueue_task`）**
   - `agent_tasks.attachments` 列（迁移 `202612090002`），随任务行下发；
   - `_collect_dispatch_attachments` 对 vod/issue/coding 复用 `_attach_list`，失败降级空清单。
3. **物化实现（`src/domains/runtime/engine/attachment_materialize.py`）**
   - `materialize_attachments`：storage_key 直连 → local_path 复制 → URL 下载；
     tmp+rename 原子写；单文件默认 20MB 超限/失败只降级记录。
   - `rewrite_prompt_attachment_refs`：物化后自检本地引用，缺失改写签名 URL（带 expires_at）。
4. **worker（`agent._execute_task_impl`）**
   - worktree 初始化之后、codearts/env 收尾之前物化附件并替换 `{{ATTACHMENTS_DIR}}`。
5. **direct（`event_pipeline._materialize_direct_workdir`）**
   - 同样在建树之后物化；优先读 `evt["attachments"]`，缺失时按 Issue 回查。
   - `local_claimer._rebuild_evt_from_task` 从任务行恢复附件清单。
6. **prompt（`src/kernel/prompt_builder.py`）**
   - `coding`：本地占位路径 + 签名 URL 兜底（带 expires_at）；
   - `issue`：非图片附件本地路径；`vod`：URL + 过期时间 + 下载指引。
7. **清理（`agent._cleanup_task_workdir` / `event_pipeline._cleanup_direct_workdir`）**
   - 将 `attachments` 加入轻文件清理列表，避免 worktree 残留未跟踪文件。

## 降级语义

任何物化/自检异常只 `log.warning`，不阻断任务；死路径一律改写为可抓取 URL。