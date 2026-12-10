# Issue #6203 方案设计

## 1. 运行时守卫（主防线）
`src/domains/runtime/im/ws_connection_lost_guard.py`

- `install()`：取 `websockets.asyncio.client.ClientConnection.connection_lost`，
  替换为 `_safe_connection_lost`，幂等（`_GUARD_MARKER` 标记 + 模块级 `_installed`）。
  `websockets<13`（无 `asyncio.client`）或导入失败 → 返回 False、静默跳过、不报错。
- `_safe_connection_lost`：
  - `recv_messages` 已存在（已 `connection_made`）→ 100% 委托原实现，正常路径行为不变；
  - 缺失 → 最小降级清理：`receive_eof` / `set_recv_exc(exc)` / `abort_pings` /
    `keepalive_task.cancel` / `connection_lost_waiter.set_result(None)` / drain waiters，
    每步 try/except best-effort，单点失败不扩散。
- `uninstall()`：仅供回归用例证明「移除守卫即失败」，生产不调用。

## 2. 接线（覆盖全部 ws_connect 入口）
各模块导入即 `_install_ws_lost_guard()`（幂等，重复导入无副作用）：
`adapters/feishu/channel.py`、`adapters/dingtalk/channel.py`、`adapters/slack/channel.py`、
`adapters/wecom/channel.py`、`feishu_async.py`。

选择导入期接入而非 connect 内调用：覆盖「注入替身 ws_connect」之外的所有真实入口，
且崩溃发生在 websocket 连接回调阶段，必须在首个 connect 之前生效。

## 3. 依赖锁定（去触发面）
- `requirements.txt` / `requirements-local.txt` / `pyproject.toml`：`websockets>=12.0,<15`。
- `requirements-worker.txt`：不声明 websockets（worker 链 stdlib + aiohttp，离线 wheels 无 websockets，
  加声明会破坏离线安装完备性校验），以 ASCII 注释固化口径。

## 4. 回归用例
`tests/runtime/im/test_issue_6203_ws_connection_lost_guard.py`
- ① 构造未 `connection_made` 的 `ClientConnection`（假 protocol），直接 `connection_lost`：
  不抛异常 + waiter 结算 + `recv_exc` 为原异常。
- ② 反证：`uninstall()` 后同场景必抛 `AttributeError(... recv_messages)`，`install()` 恢复。
- ③ 幂等：两次 `install()` 返回 True 且函数对象不变。
- ④ 接线：导入 5 个适配器模块后 `ClientConnection.connection_lost` 带守卫标记。
- ⑤ 代理早断：本地代理 stub 回 `200 Connection established` 后立即断开，`websockets.connect`
  只抛连接类异常，事件循环异常处理器不出现 `recv_messages` 相关错误（<15 自动 skip）。

## 5. 风险
- 锁 <15 失去 15.x 自动代理解析 → 依赖代理出网的部署需显式传 `proxy`，PR/发布说明标注。
- websockets 内部属性随版本变化 → 守卫用 `getattr` + try/except，`install()` 幂等；
  版本区间锁定。
- 代理用例时序 → 端口 0 动态分配、socket 超时 10s、只断言异常类型与日志内容。