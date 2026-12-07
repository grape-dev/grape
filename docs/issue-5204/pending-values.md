# Issue #5204 待决策数值（pending-values）

落地来源：MR !3108 架构守护 3.0 复审（207508881）F2/B2 占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_DEFAULT_TTL_SECONDS = 300.0`（`src/domains/runtime/vcs/pr_resync.py`，
  定义处，env `GRAPE_PR_PUSH_TIP_TTL` 可覆盖）：
  实测定案（第 5 轮补链后）：provider 侧实测见 evidence-v2/
  push_tip_ttl_measurement.md 三口径——平台事件流推导（push_tip_ttl_
  event_stream.py + push_tip_ttl_eventstream_raw.json）+ 真实 provider 轮询
  （push_tip_ttl_provider_poll.py + push_tip_ttl_provider_raw.json，3 轮，
  MR !3108 自身分支 push 后首个请求即返回新 head）+ 本地下界留档
  （push_tip_ttl_bench.py，P95 3.08ms）。正常路径滞后秒级以内，300s 余量
  >10×；事件流 2 条 stale 样本为「head 冻结 >2h」病态（值级陈旧，由
  pr_resync 权威 tip 覆写治理，非 TTL 窗口问题）。维持 300。
