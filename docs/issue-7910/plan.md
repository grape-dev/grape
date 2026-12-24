# Issue #7910 — 方案设计

## 技术方案
- 平台卡：`PlatformCard.scheme` 从 `api_base`/`download_base` 解析（默认 https）；私网主机（RFC1918/loopback/link-local/内部域名）允许 http api_base，公网 http 仍拒绝。
- `repo_web_urls`：新增 scheme 感知与 `repo_url`（仓库根 web_url）派生；issue/pr/file URL 使用同一 scheme。
- 仓库响应：`/api/repos/member`、`/api/repos/managed`、组织仓库列表、创建/托管响应、dashboard 响应补 `web_url`。
- 前端：`platformRepoUrl` 仅覆盖内置平台；视图优先消费后端 `web_url`，未命中返回空/不渲染错误链接。
- 子组路由：`src/kernel/subgroup_routing.py` 统一为含 `/{owner}/{repo}`（或 `{repo_name}`）的路由追加 `/{owner:path}/{repo}` 变体，后注册、按路径长度降序、`include_in_schema=False`。
- Provider 解析：`provider_for_repo`（上下文/repo_key/登记）接入 `validate_owner_repo` 与 `git_repo_api._provider`；`validate_owner_repo` provider 默认空串。

## 待决策清单
- 子组路由消歧结果缓存 TTL：`GRAPE_SUBGROUP_ROUTING_CACHE_TTL` 未配置时不缓存（每次按候选路径定向查询 `managed_repos`）；缓存窗口 `<undecided: 子组路由消歧可接受陈旧窗口与请求路径 managed_repos 查询频次测量>`，需压测后由部署显式配置。
- 子组路由消歧缓存容量：`GRAPE_SUBGROUP_ROUTING_CACHE_MAX_ENTRIES` 未配置时不设硬编码上限（仅按 TTL 清理过期项）；容量 `<undecided: 需要子组路由并发工作集与内存预算测量>`，待压测后显式配置。
- 子组路由消歧查询范围：普通两段仓库请求（含 issue/PR 等尾随参数）走不查库快速路径；仅子组多级 owner 歧义路径按候选路径定向查询 `managed_repos`，DB 查询在缓存锁外执行。
- 子组路由性能验证：普通仓库请求路由匹配覆盖 ≥50tps、p95 <200ms 断言（`test_subgroup_routing_ordinary_request_throughput`），实测数据随 PR 评论回填。
