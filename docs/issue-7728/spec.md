# Issue #7728 需求文档

以 `seen_store.py`（内存有界集合 + 后台批量 flush + 冷启动查库）为基准统一 IM 入站去重契约：

- 统一引擎热路径（`engine/dedup.py`）改为纯内存判定 + 有界队列后台批量 flush，保留 claim/lease/release。
- 键语义统一为「渠道身份（installation/app）+ message_id」，同 app 重启不重放、跨渠道不串扰。
- 六渠道 `channel.py` 的私有 seen 去重/裁剪收编到 `adapters/common/seen.py`，统一 TTL 与淘汰上界。
- 飞书链路行为不变；`InMemoryDedupStore` 明确为测试/嵌入式边界，移除无调用方的 `Verdict.LEGACY_SEEN`。
- outbox 轮询空转量化并落地租约读缓存、过期扫描降频与空闲退避/同进程唤醒。
- 新增每渠道消息/DB 往返指标与 `adapters/common/seen.py` 收编棘轮门禁（进 `make lint`）。
