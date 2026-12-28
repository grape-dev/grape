# Issue #7909 待决策数值（pending-values）

登记来源：PR #4607 复审架构守护 B2（Critical）——`useKeyAdmin.js` 新增
`MAX_EFFECTIVE_CONCURRENCY = 6` 缺少本项目实测出处，按数值五源闸门登记。
定案后保留本节记录，并同步更新代码注释、移除 `<undecided: …>` 占位。

## 待决策数值

- `MAX_EFFECTIVE_CONCURRENCY = 6`（`src/api/frontend/app/src/views/permissions/useKeyAdmin.js`
  定义处，编译期前端常量，env override 不适用）：
  `/authz/effective` 核验请求的页内并发上限；单位=同时在途请求数；边界=超出的
  请求在 `limitedEffective()` 内按 FIFO 排队，成功或失败都释放配额，不丢弃请求。
  当前 6 为临时工作值，取自 Chromium 每源 HTTP/1.1 连接默认上限 `kNormal=6`
  （`net/socket/client_socket_pool_manager.cc`，
  https://chromium.googlesource.com/chromium/src/+/refs/heads/main/net/socket/client_socket_pool_manager.cc），
  用于限制仓库行 `scopes × capabilities` 扇出对后端 `/authz/effective` 的瞬时并发；
  <undecided: 需要 /authz/effective 扇出规模（仓库数 × 能力项）与端到端耗时实测
  （含目标浏览器 HTTP/2 多路复用下的单源并发表现）来收敛该上限>。