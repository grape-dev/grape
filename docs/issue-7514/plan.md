# Plan: Issue #7514

> This doc contains no real IP, domain, password, account or token.

## 改动

`list_plugins` 的 usage_map 段拆成「锁内取回原始行 / 锁外解析累加」两阶段：

```python
with db_lock:
    _uc = db.cursor()
    _usage_rows = _uc.execute("SELECT nodes_json FROM devops_pipeline_scene").fetchall()
for _r in _usage_rows:            # 锁外：反序列化 + 按插件名累加
    ...
```

- 保留单一外层 `try/except`：`LockAcquireTimeout` / SELECT 失败仍降级为空 usage_map 并
  `log.warning("plugins usage_map build failed: ...")`；单行坏 JSON 仍 `continue`。
- 锁序与锁段数量不变：不并入 `:501` 列表查询锁段，也不扩大 liked_by_me 批量锁段。
- 行读取仍在锁内完成，因此「一次 SELECT 的快照」语义与改造前一致。

## 为什么不是缓存

TTL 预聚合需要接场景写路径失效，才不长期脏读；锁外解析已把持锁时间与解析量解耦，
满足实时新鲜度要求。压测不达标再另立单。

## 验证

- 锁边界：`tests/mgmt/test_issue_7514_plugins_usage_lock.py` 用计数锁代理记录 `json.loads`
  被调用时的持锁深度，断言为 0（改造前为 1，先红后绿）。
- 口径回归：节点引用计数、坏 JSON/空串/NULL 跳过、场景 nodes_json 更新后下次请求即最新值。
- 既有回归：`tests/mgmt` 全量（含插件列表/搜索/点赞/scope 用例）。
- 持锁实测：150 场景 / 1000 场景数据集下包装 db_lock 记录每次持有秒数。