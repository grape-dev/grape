# Issue #8006 需求文档

## 目标
修复观测页「设备与引擎 → 资源趋势」请求 `GET /api/obs/runtimes/history?range=6h&repo=grape-dev%2Fgrape` 对已托管仓库返回 404 `repo not found` 的问题，恢复趋势图渲染，同时严格保留未授权仓库 404 契约。

## 现象
- 页面请求返回 404 `{"detail":{"code":404,"message":"repo not found"}}`，外部同参同头请求返回 200。
- 同仓其它 obs 接口正常；带 `X-Repo-Key` 时曾偶发 503 `db_lock_acquire_timeout`。

## 根因
`src/domains/insight/observability/overview.py::visible_repo_keys` 以全量仓库列表投影 `_filter_repos` 解析可见仓库，并用宽泛 `except Exception` 把任何读取失败折叠为空列表；页面并发加载触发 `db_lock` 等锁超时（与 503 `db_lock_acquire_timeout` 同源）时，可见集合被误判为空，`_scope_keys` 随即抛 `RepoNotVisible` 转成 404 `repo not found`。同时托管关系兜底只在个人作用域按 owner 名生效，团队组织上下文缓存未命中/列表投影失败时不会恢复已托管仓库。

## 范围
- 修改 `src/domains/insight/observability/overview.py` 可见仓库解析：锁超时等瞬时失败透传为可重试错误，不冒充 404；补齐托管关系（组织成员/本人托管）兜底；个人作用域走轻量缓存键，避免无关列表投影查询放大锁竞争。
- 修改 `src/domains/mgmt/repo_visibility.py`、`src/domains/mgmt/user/db.py`、`src/domains/mgmt/routes/repos.py`：托管关系读取不再吞掉 `LockAcquireTimeout`。
- 不涉及 DDL、表结构或前端接口契约变更。

## 验收
- 已托管仓库的 `/api/obs/runtimes/history?repo=...` 在缓存未命中/组织过滤/列表投影失败场景下仍可见并返回 200。
- 未授权仓库保持 404 `repo not found`。
- 瞬时锁超时不被转成 404。
- 新增测试覆盖上述场景，现有测试通过。