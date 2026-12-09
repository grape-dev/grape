# Plan: Issue #3244

## 改动点

`src/domains/runtime/engine/takeover.py` · `finish_takeover`

幂等分支处理顺序：

1. `outcome` 合法性校验（400 `bad_request`）——保持原样。
2. **新增**：`status != active` 时按状态细分：
   - `finished` → 继续原有幂等逻辑（事件终态补写 + handoff 补派发 / `changed:false`）。
   - `expired` → `TakeoverError(409, "session_expired", ...)`，extra 带
     `status` / `recovery=restart_takeover` / `recovery_hint`。
   - `aborted` → `TakeoverError(409, "session_aborted", ...)`，同样带恢复指引。
   - 其它未知终态 → `TakeoverError(409, "session_not_finishable", ...)` 兜底，杜绝假成功。
3. 入口代际围栏 `assert_run_generation` 保持在最前，旧代写入仍是 `409 stale_run`。

路由层 `_err()` 将 `TakeoverError.extra` 合并进响应体，无需改动路由。

## 错误响应示例（expired）

```json
{
  "ok": false,
  "code": "session_expired",
  "message": "接管会话已过期，本次收尾未生效；请重新发起接管或等待平台回派该节点",
  "request_id": "...",
  "status": "expired",
  "recovery": "restart_takeover",
  "recovery_hint": "请重新发起接管（takeover_start）或等待平台回派该节点"
}
```

## 兼容性

- 仅收紧非 `finished` 的终态：`finished` 幂等语义与 `active` 正常路径完全不变。
- 既有调用方（dsh-web / grape-kit）收到 409 后可按 `code` / `recovery` 提示用户重新接管。