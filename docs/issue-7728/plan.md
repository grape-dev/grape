# Issue #7728 方案设计

1. **共享 seen helper**：`src/domains/runtime/im/adapters/common/seen.py` 提供 `SEEN_TTL_SECS`、`SEEN_MAX`、`trim_seen`、`prune_seen`、`mark_seen`、`load_seen` 与统一键 `seen_key`。六渠道只保留存储容器与调用。
2. **引擎去重**：`SqliteDedupStore` 放回 `engine/dedup.py`，每 installation 有界内存集 + 待写有界队列；冷启动经 `mgmt.public.inbound_dedup_load` 一次查库；后台线程按 3s 批量提交。`mark(persisted=True)` 在 `append_message` 同事务已推进 marked 后撤销 claim 待写，正常路径不额外写库。
3. **接线收敛**：`engine_wiring` 为非飞书五渠道注入统一 `seen_store` 回调；飞书沿用原 `seen_store` 默认路径。绑定读写不改。
4. **outbox**：按轮缓存租约归属（5s）、过期扫描每 10 轮一次、空轮询指数退避上限 5s、同进程入队唤醒；指标量化空转。
5. **观测/门禁**：`src/kernel/im_dedup_metrics.py` 提供每渠道消息/DB 往返/outbox 轮询计数；`scripts/check_im_seen_dedup.py` 棘轮登记存量私有 seen 容器并禁止新增 `_trim_seen`/`_mark_seen`/手写成员判断，接入 `make lint`。
6. **回归**：新增 `tests/runtime/im/test_issue_7728_seen_contract.py` 覆盖重启不重放、跨渠道隔离、takeover 语义、persisted 不重复写、seen_store 重启、helper TTL/上界、outbox 空转查询。
