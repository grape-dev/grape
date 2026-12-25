# Issue #6923 方案设计

## src/kernel/worker_package.py
- 新增 `_rebuild_trigger_stamp()`：哈希 `worker_package.py` 自身内容 + `_pythons_fingerprint(_scan_pythons())` + `_wheels_fingerprint()`，写入 `CACHE_DIR/.rebuild-stamp`（新 marker）。
- `build_package()` 缓存命中判定改为：`PKG_PATH` 存在 ∧ marker == 当前窄口径戳 ∧ 包内 VERSION == `_compute_worker_code_version()`（第二道防线原样保留）。删除「`cur == package_version()` 全量指纹比对」——git commit/无关源码变更不再触发重建；wheels/python/打包器/manifest 代码变更仍触发（manifest 变更经第二道防线收敛，worker 自更新语义不变）。`VERSION_PATH` 仍写全量版本（信息性，供排障）。
- 新增单飞在途合并：`start_background_build()`（幂等：在飞即返回）、`background_build_status()`（返回 state=building|ok|failed + 时间戳）；`_bg` 状态登记锁内只登记、不做 IO，构建 IO 全在后台线程。
- 构建重活路径计时：>10s WARNING、异常 ERROR，均带 pkg/code 戳。

## src/domains/runtime/routes/runtime.py
- 抽出共享 `_serve_cached_worker_package(nginx_redirect: bool)`：
  - `PKG_PATH` 存在 → 直接下发（公开端点保留 GRAPE_WORKER_NGINX_REDIRECT/X-Accel-Redirect 与并发 429 限制）；戳失配时 log stale 标记 + `start_background_build()`，绝不请求内重建。
  - 无包 → `start_background_build()` + 503 + `Retry-After`，错误体区分「构建中」/「上次构建失败」。
- 两个端点（`:4402` 公开 / `:4448` 鉴权）改走该只读路径。

## 测试
- `tests/kernel/test_worker_package_build_lock.py` 扩展：单飞在途合并（并发 start_background_build 只跑一次构建）、构建失败状态、耗时日志分级、窄口径戳回归（git/无关变更不触发重建）。
- `tests/runtime/test_worker_package.py`：端点行为用例（命中直出 / 冷启动 503+Retry-After / 失配发上一版+后台重建 / 构建失败错误体可区分）；`test_latest_and_package_with_auth` 适配只读语义（先 build_package 预热缓存）。

## 风险
- 窄口径删全量指纹比对可能漏重建 → 第二道防线（包内 VERSION vs 代码版本）保留并回归测试。
- 测试桩与真实构建隔离沿用既有 fixture（_pip_download_wheels fake / wheels 目录隔离）。
