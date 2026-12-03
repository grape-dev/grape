# Plan: Issue #5148

## 实现路径
1. 在 `src/domains/runtime/routes/webhook.py::_cross_pipeline_handoff` 成功分支，用既有单点 `_a2a_event_payload(seq, "running", target_node, f"#{issue_number}")` 回显 `event`，与场内派发 `_augment_a2a_dispatch_response` 保持同口径（只增字段，不改既有字段）。
2. 仅成功分支补齐；失败/拒绝路径已有 `status`/`handoff_result`/`skipped` 明确语义，不在本次变更范围。
3. 新增 `tests/runtime/test_issue_5148_a2a_new_event_downstream.py`：
   - 新建即时：`_cross_pipeline_handoff` 成功响应含 `event`，CLI 无需回查即可判定 running；
   - 延迟命中：追加后按 seq 调 `GET /api/a2a/status` 返回 `found=true`；
   - 真实不存在：不存在的 seq 返回 `found=false` 且 events 为空。
4. 运行相关测试、`make lint`、`python3 scripts/check-arch.py`。

## 兼容性
- `event` 为既有响应字段（场内派发/幂等/排队响应已使用），CLI 检测到即跳过状态回查；旧调用方忽略新增键，向后兼容。
- 不触碰交交接协议、幂等键、去重规则与 `/api/a2a/status` 查询语义。