# Issue #5068 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `GRAPE_TRANSIENT_RETRY_BUDGET` 默认 `900`（`src/kernel/config.py`，
  定义处，同名环境变量可覆盖）：
  实测定案：现网 469 个已完成事件 duration 实测 P95=1283s / max=3092s /
  >6h=0；budget 为累计退避等待上限（默认 MAX=3/BASE=10 下实际仅 70s），
  P95+实际退避=1353s < 1800s（30min 判死线），900 封顶最坏 2183s 仍远 <
  6h，维持 900（evidence-v2/transient_budget_measurement.md，口径=生产
  events API 单仓 500 样本）。
