# Issue #5204 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_DEFAULT_TTL_SECONDS = 300.0`（`src/domains/runtime/vcs/pr_resync.py`，
  定义处，env `GRAPE_PR_PUSH_TIP_TTL` 可覆盖）：
  <undecided: 需要 push→读 请求间隔分布与 provider 分支/详情查询滞后 P95 测量>。
  当前 300.0 为临时工作值（「与 webhook 租约同量级」为设计推演口径，非五源）。
  权重最高（决定读放大与陈旧窗口），按复审整改顺序须最先定案，其后才定
  Issue #5166 重试参数与 Issue #5068 总预算。
