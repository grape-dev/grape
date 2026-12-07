# Issue #5166 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `CASCADE_ATOMIC_RETRY_ATTEMPTS = 3` / `CASCADE_ATOMIC_RETRY_BASE_SECONDS = 0.05`
  / `CASCADE_ATOMIC_RETRY_MAX_SECONDS = 0.5` / `CASCADE_ATOMIC_RETRY_JITTER_RATIO = 0.25`
  （`src/domains/runtime/engine/cascade.py`，四常量定义处，同名环境变量可覆盖）：
  <undecided: 需要同事务终态写锁冲突率与副本并发相位实测，并确认部署副本数上界>。
  当前 3 / 0.05 / 0.5 / 0.25 均为设计推演口径的临时工作值，非项目实测、非厂商
  /RFC 值、无业务要求原文。定案顺序：须在 Issue #5204 的 provider 往返实测之后。
