# Issue #5166 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `CASCADE_ATOMIC_RETRY_ATTEMPTS = 5` / `CASCADE_ATOMIC_RETRY_BASE_SECONDS = 0.05`
  / `CASCADE_ATOMIC_RETRY_MAX_SECONDS = 1.0` / `CASCADE_ATOMIC_RETRY_JITTER_RATIO = 0.5`
  （`src/domains/runtime/engine/cascade.py`，四常量定义处，同名环境变量可覆盖）：
  实测定案：sqlite 同相位锁风暴实测（8/16/32 线程，busy_timeout=0 冲突显形）：
  无退避冲突率 87.5%~96.9%；原值（3/0.05/0.5/0.25）残余失败率 10%（8 线程）
  ~54%（32 线程）；改 5 次 + jitter±0.5 + max 1.0 后 32 线程（8× 副本上界）
  同相位 0 残余失败，最坏总退避 ≈1.55s 仍在终态回报时限内（evidence-v2/
  cascade_retry_measurement.md，网格数据含 20 轮/组）。
