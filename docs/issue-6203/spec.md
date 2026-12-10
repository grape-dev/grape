# Issue #6203 需求文档：asyncio 连接关闭回调 AttributeError

## 现象
grape-mgmt 进程 asyncio 组件 1 小时重复抛 ERROR 12 次（ecs-grape-master-001）：

```
websockets/asyncio/connection.py:1018 in connection_lost
    self.recv_messages.close()
AttributeError: 'ClientConnection' object has no attribute 'recv_messages'
```

## 根因（已本地复现）
- 依赖声明无上界（`websockets>=12.0`），生产解析到 **15.0.1**。
- 15.x 的 `connect()` 默认 `proxy=True`，自动读取 `HTTPS_PROXY/ALL_PROXY`；代理已连上、
  TLS/HTTP 升级握手被对端提前断开时，`start_tls` 失败，asyncio 对**尚未 `connection_made`**
  的 `ClientConnection` 调 `connection_lost`。
- 15.0.1 的 `connection_lost` 无条件 `self.recv_messages.close()`，而 `recv_messages`
  只在 `connection_made` 中初始化 → AttributeError，连接释放路径被打断。
- 版本事实：12.0 的 asyncio 实现无该崩溃路径；13.1/14.0 不支持自动代理；自动代理是 15.x 引入。
  本地用 14.2 验证：同一「未 connection_made 即 connection_lost」路径同样会抛该 AttributeError，
  故守卫在锁定区间内仍有价值（锁 <15 是去掉代理触发面，守卫是消除未初始化路径）。

## 范围
- 新增 IM 运行时连接关闭回调守卫（单点收敛，feishu / feishu_async / dingtalk / slack / wecom 共用）。
- `websockets` 声明锁定 `>=12.0,<15`：`requirements.txt`、`requirements-local.txt`、`pyproject.toml` 一致；
  `requirements-worker.txt` 不声明 websockets（worker 链只用 stdlib + aiohttp，离线 wheels 无该包），
  以注释固化口径，避免出现无界声明。
- 新增回归用例：「未 connection_made 即 connection_lost」+「代理握手早断」。

## 不在范围
- 不改第三方 websockets 源码/fork；不重构 IM 通道生命周期；
- 不处理 sandbox（hermes ACP）侧的 websockets==15.0.1 固定版本——那是独立进程、独立依赖清单。

## 验收
- 用例①在 13/14/15 下通过，且移除守卫必失败；用例②在 15.x 下验证事件循环零该 ERROR 栈（<15 自动 skip）。
- 114 全量 `tests/runtime/im` 无新增失败（存量 11 条与环境/DB 相关，与本次无关）。
- 三份（requirements / local / pyproject）解析结果 <15。
- 部署后 ≥1 小时窗口内该 ERROR 栈归零。