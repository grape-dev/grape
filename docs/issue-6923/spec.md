# Issue #6923 需求文档

## 问题
`GET /api/runtime/grape-worker.tar.gz`（公开，runtime.py:4402）与 `GET /api/runtime/install/package`（rta_ 鉴权，:4448）在请求内同步调用 `build_package()`。缓存戳失配时触发 79MB 全量重建（rt 4–46s），无 singleflight/在途合并：并发重试形成「重建→慢→502→重试→再重建」正反馈，26 分钟 23 次下载 0 成功，并拖垮同实例其它端点。

## 目标行为
1. 下载端点只读缓存产物：命中直接下发（保留 X-Accel-Redirect 模式）；失配优先发上一版可用包并触发后台单飞重建；无任何可用包时 503 + Retry-After，错误体可区分「构建中/构建失败」。
2. 缓存戳口径拆分：重建触发戳只对真正影响包重内容的输入（双架构 python 运行时目录、固化 wheels、`worker_package.py` 自身）做哈希 + 保留包内 VERSION 与代码版本比对（第二道防线）；不再用含 git commit 的全量 `package_version()` 做缓存戳（无关源码变更不再触发重建）。包内 VERSION/自更新比对语义（`worker_code_version()`/`_compute_worker_code_version()`）不动。
3. 构建单飞 + 在途合并：同一时刻至多一个后台构建，并发下载共享同一构建结果；锁内只登记、IO 在锁外。
4. 构建耗时可观测：>10s WARNING / 失败 ERROR，带 pkg/code 戳；发上一版时记录 stale 标记。

## Out of Scope
#6865（锁内重活外移，PR #3841）、#4428（包体积裁剪）、#6829（db_lock 链路）。
