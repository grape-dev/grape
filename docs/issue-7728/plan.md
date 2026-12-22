# Issue #7728 方案设计

1. **共享 seen helper**：`src/domains/runtime/im/adapters/common/seen.py` 提供 `SEEN_TTL_SECS`、`SEEN_MAX`、`trim_seen`、`prune_seen`、`mark_seen`、`load_seen`；统一按 `(installation/app identity, message_id)` 分区。六渠道只保留存储容器与调用。
2. **引擎去重**：`SqliteDedupStore` 放回 `engine/dedup.py`，每 installation 有界内存集 + 待写有界队列；冷启动经 `mgmt.public.inbound_dedup_load` 一次查库；已装载分区由后台线程按 `SEEN_FLUSH_INTERVAL_SECS` 周期重建，`seen()` 热路径纯内存，跨进程 release/claim 变更最迟在该周期（默认 3s，最终一致）后可见；claim 走跨进程原子 `inbound_dedup_claim`，mark/release 后台按统一节拍批量提交。`mark(persisted=True)` 仅在 `append_message` 确认同事务推进 marked 后撤销待写，正常路径不额外写库；落库失败保留待写。
3. **接线收敛**：`engine_wiring` 为非飞书五渠道注入统一 `seen_store` 回调，`seen_store` 提供全渠道统一后台 flush 调度；飞书沿用原 `seen_store` 默认路径。绑定读写不改。
4. **outbox**：按轮缓存租约归属（默认 5s）、过期扫描每 10 轮一次、空轮询指数退避上限默认 5s、同进程入队唤醒；数值均保留 `<undecided>` 标记与 `docs/issue-7728/pending-values.md` 登记；指标量化空转。
5. **观测/门禁**：`src/kernel/im_dedup_metrics.py` 提供每渠道消息/DB 往返/outbox 轮询计数；去重与 outbox 接入 `feature_span`/`feature_profile`；`scripts/check_im_seen_dedup.py` 棘轮登记存量私有 seen 容器并禁止新增 `_trim_seen`/`_mark_seen`/手写成员判断，移除自助更新基线开关，接入 `make lint`。
6. **回归**：`tests/runtime/im/test_issue_7728_seen_contract.py` 覆盖重启不重放、失败后重启不重放、跨渠道隔离、跨进程 takeover 原子 claim、跨进程 release 按后台刷新节拍可见性、release 后不被旧快照复活（含 save_and_mark）、持久化失败保留待写、正常路径每条消息 ≤1 次 DB 往返（冷启动 load 单列，稳态仅 claim）、seen_store 后台 flush/重启与失败窗口装载合并、helper TTL/上界、outbox 空转查询与 run 退避/唤醒、五渠道 seen 回调接线、非法 env 值回落；`tests/mgmt/test_feishu_async.py` 覆盖飞书 seen 持久化/装载/过期清理。
