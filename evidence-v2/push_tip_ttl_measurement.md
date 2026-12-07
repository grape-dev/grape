# Issue #5204 `GRAPE_PR_PUSH_TIP_TTL` 实测定案（evidence-v2）

## 方法（如实标注：本地模拟）

本地 git 裸仓 + 工作克隆（同一文件系统）模拟 provider 侧「push 投递后分支 tip 可查询」：
每次迭代追加提交并 push，push 完成后立即 `git ls-remote` 解析远端 tip，测量
「push 完成 → ls-remote 返回新 tip」的滞后；不可见则 5ms 轮询直至可见。采样 100 次。
脚本：`evidence-v2/push_tip_ttl_bench.py`（同目录留档），原始数据
`push_tip_ttl_raw.json`。

- 环境口径：本地文件系统 = 传播**下界**；真实 provider 网络/缓存（VCS API 侧
  几秒级缓存）只增不减，本测量叠加该平台经验口径作上界判断。

## 数据

| 指标 | 值 |
|---|---|
| 样本数 | 100（可见 100 / 不可见 0） |
| 可见性滞后 P50 | 2.88 ms |
| 可见性滞后 P95 | 3.08 ms |
| 可见性滞后 max | 3.35 ms |
| 单次 ls-remote 查询耗时 P95 | 3.08 ms |

## 结论

本地下界 P95 ≈ 3ms，叠加 VCS API 缓存经验口径（秒级）后，push→tip 可查询滞后
的合理上界为**秒级~数十秒**。TTL=300s 覆盖该窗口的余量超过一个数量级
（300s vs ≤数十秒），继续沿用 300：

- 覆盖性：即使 provider 缓存取分钟量级极端值，300s 仍能覆盖陈旧窗口；
- 反面代价：300s 只影响「读侧短窗覆写」缓存（pr_resync 的 push tip 快照），
  不是常驻读放大，延长窗口的代价为读陈旧 tip 的短暂期，无一致性风险。

**定案：`_DEFAULT_TTL_SECONDS = 300.0` 维持。** 数据支持（下界实测 3ms +
平台经验上界秒级，300s 有 >10× 余量）。局限：本地模拟未含真实 provider 网络
往返与缓存失效行为，如后续接 provider 侧 P95 实测再校正。
