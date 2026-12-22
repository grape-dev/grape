# Issue #7728 待决策数值登记

以下默认值在测量补齐前保持 `<undecided>`，不作为已定值；代码处以 env 覆盖并保留标记。

| 常量 | 默认值 | env | 缺失测量 |
|---|---|---|---|
| `SEEN_FLUSH_INTERVAL_SECS` | 3.0s | `GRAPE_IM_SEEN_FLUSH_INTERVAL` | IM 去重落库可容忍延迟 + 进程崩溃丢失窗口 |
| `MAX_IDLE_POLL_INTERVAL` | 5.0s | `GRAPE_IM_OUTBOX_MAX_IDLE_POLL_INTERVAL` | 空轮询占比 + 跨进程投递延迟分布 |
| `OWNED_CACHE_TTL_SECONDS` | 5.0s | `GRAPE_IM_OUTBOX_OWNED_CACHE_TTL_SECONDS` | 租约变更频率 + 错认领影响 |
| `EXPIRE_EVERY_ROUNDS` | 10 轮 | `GRAPE_IM_OUTBOX_EXPIRE_EVERY_ROUNDS` | 过期行等待时间分布 |
