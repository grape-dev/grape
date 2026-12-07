# Issue #5204 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_DEFAULT_TTL_SECONDS = 300.0`（`src/domains/runtime/vcs/pr_resync.py`，
  定义处，env `GRAPE_PR_PUSH_TIP_TTL` 可覆盖）：
  实测定案：本地 push→tip 可见性滞后 P95 实测 3.08ms（100 样本下界，脚本/数据
  见 evidence-v2/push_tip_ttl_bench.py 与 push_tip_ttl_raw.json），叠加 VCS API
  缓存秒级经验上界，300s 覆盖余量 >10×，维持 300（evidence-v2/
  push_tip_ttl_measurement.md）。
