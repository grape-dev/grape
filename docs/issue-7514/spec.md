# Spec: Issue #7514 — list_plugins 的 usage_map 解析移出全局 db_lock

> This doc contains no real IP, domain, password, account or token.
>
> 完整需求与验收以 Issue #7514 正文及 Spec 评论为准；本文记录实现基线。
> 目标分支：`dev-liufei`；派发快照 `af008b4c`（与开发分支基线一致）。

## 问题

生产 Loki（<timestamp>，<host>）：

```
db_lock hold max exceeded held=5.19s limit=5.00s owner=/api/plugins
```

holder_stack 落在 `src/domains/mgmt/routes/plugins.py` 的 `list_plugins`。该函数把
`SELECT nodes_json FROM devops_pipeline_scene` 的**全量行读 + 逐行 `json.loads` + 按插件名累加**
整段放在 `with db_lock:` 内，持锁时间随场景数线性增长。同窗口并发 `/api/issues/{owner}/{repo}`
等锁 5.01s 耗尽前台预算（`DB_LOCK_ACQUIRE_TIMEOUT_S`）后返回 503（总耗时 8.3s）。

## 口径（不变）

`usage_count` = `devops_pipeline_scene.nodes_json` 中各节点 `plugins` 数组的引用次数，按插件名累加；
取不到为 0。返回字段、分页（page/page_size/total）、筛选（scope/org/q/category_id）、
排序（updated_at DESC / like_count DESC）逐条不变。

## 范围

- In：`list_plugins` usage_map 段的锁边界拆分；同函数 `:501` 列表查询与 liked_by_me 锁段审视；
  锁边界与口径回归测试。
- Out：表结构/DDL/索引/落库预聚合；TTL 预聚合缓存；`/api/obs/trace`（#7499 另行）。

## 验收

1. 100+ 场景下 `GET /api/plugins` 单次 db_lock 持锁 <1s；同窗口并发 /api/issues 不因等锁 503。
2. `json.loads` 与 usage_map 累加在 db_lock 之外，锁内仅行读取；`:501` 与 liked_by_me 锁段不扩大。
3. 分页/筛选/排序/字段/usage_count 与改动前逐条一致。
4. 坏 JSON/空值容错与降级 warn 保留；场景增删/节点 plugins 变更后下次请求即为最新值。
5. 新增测试覆盖锁边界与口径回归；ruff/py_compile 通过。