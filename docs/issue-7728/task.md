# Issue #7728 任务拆解

- [x] T1 新增 `adapters/common/seen.py` 共享 helper 与统一 TTL/上界
- [x] T2 六渠道 `channel.py` 收编 `_trim_seen`/`_mark_seen` 到共享 helper
- [x] T3 `seen_store.py` 统一 TTL、暴露重启装载/持久化回调与指标
- [x] T4 `engine/dedup.py` 重构 `SqliteDedupStore` 为内存热路径 + 后台批量 flush + 冷启动查库，保留 claim/lease
- [x] T5 `engine_wiring.py` 收敛接线；router 正常路径 mark(persisted=True)
- [x] T6 `mgmt/public` 增加批量装载/批量落库原语
- [x] T7 `outbox.py` 轮询空转降频/缓存/唤醒
- [x] T8 新增 `im_dedup_metrics` 指标与 collect 登记
- [x] T9 `check_im_seen_dedup.py` 棘轮门禁接入 `make lint`
- [x] T10 新增多渠道去重回归测试
