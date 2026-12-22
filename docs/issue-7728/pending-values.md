# Issue #7728 待决策数值登记

以下默认值是 env 缺省时的回落值，在测量补齐前按 `<undecided>` 对待，不作为已定值；代码处均以 env 覆盖并保留 `<undecided>` 标记。

| 常量 | 默认值 | env | 缺失测量 |
|---|---|---|---|
| `SEEN_FLUSH_INTERVAL_SECS` | 3.0s | `GRAPE_IM_SEEN_FLUSH_INTERVAL` | IM 去重落库可容忍延迟 + 进程崩溃丢失窗口 |
| `MAX_IDLE_POLL_INTERVAL` | 5.0s | `GRAPE_IM_OUTBOX_MAX_IDLE_POLL_INTERVAL` | 空轮询占比 + 跨进程投递延迟分布 |
| `OWNED_CACHE_TTL_SECONDS` | 5.0s | `GRAPE_IM_OUTBOX_OWNED_CACHE_TTL_SECONDS` | 租约变更频率 + 错认领影响 |
| `EXPIRE_EVERY_ROUNDS` | 10 轮 | `GRAPE_IM_OUTBOX_EXPIRE_EVERY_ROUNDS` | 过期行等待时间分布 |
| `_PARTITION_IDLE_SECS` | 60.0s | `GRAPE_IM_DEDUP_PARTITION_IDLE_SECS` | 分区活跃间隔分布 + 淘汰后冷启动重装成本 |
| `_PARTITION_LOCK_STRIPES` | 64 | `GRAPE_IM_DEDUP_PARTITION_LOCK_STRIPES` | 活跃 installation 并发分布 + 哈希条带碰撞等待 |

## outbox 空闲上界说明（`MAX_IDLE_POLL_INTERVAL`）

在无待投递行的稳态下，每个 `OutboxConsumer` 的 DB 查询上界可推算为：

- `owned_installations` 查询受 `OWNED_CACHE_TTL_SECONDS`（默认 5s）节流，≤ 0.2 次/s；
- `claim_batch` 索引查询每轮一次，空轮询退避封顶 `MAX_IDLE_POLL_INTERVAL`（默认 5s），≤ 0.2 次/s；
- `expire_overdue` 每 `EXPIRE_EVERY_ROUNDS`（默认 10 轮）一次，≤ 0.02 次/s。

合计 ≤ ~0.42 次 DB 查询/s/consumer，其余时间阻塞在 `asyncio.wait(timeout=wait)` 定时等待，
无忙轮询。上界由上述三个已登记节拍常量决定；CPU/DB 实测仍待补齐后固化默认值。

## dedup 后台刷新上界说明（`_PARTITION_IDLE_SECS`）

`SqliteDedupStore.refresh_loaded` 只刷新最近活跃（距上次 `seen/try_claim/mark/release`
≤ `_PARTITION_IDLE_SECS`，默认 60s）的已装载分区：每个活跃分区每次刷新 1 次
`inbound_dedup_load`，即 ≤ 1/`SEEN_FLUSH_INTERVAL_SECS`（默认 ≤ ~0.33 次/s/活跃分区）；
超过该时长未触达的分区停止刷新，并在无待写/在途变更时从内存与 `_loaded` 淘汰，下次触达
冷启动重装 1 次（空闲淘汰后该分区首条消息需先冷启动 load 再 claim，计 2 次往返，
属正常路径每消息 ≤1 次口径的冷启动例外）。DB 刷新读取在锁外执行，仅当前分区的
合并/换入持分区锁，除不同 installation 哈希到同一条带时的碰撞等待外不阻塞其他
分区的 claim/mark/release；分区锁按 `_PARTITION_LOCK_STRIPES`（默认 64，待决策）
条带分桶，碰撞概率由活跃 installation 并发分布决定。刷新查询率由窗口内活跃分区数
决定，不随进程历史装载总数增长，常驻内存分区数同样以该窗口为界。默认 60s 待按
分区活跃间隔分布与重装成本实测后固化。
