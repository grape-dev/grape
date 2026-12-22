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

- `_DEFAULT_CACHE_MAX_ENTRIES = 4096`（`src/domains/runtime/vcs/pr_resync.py:73`，
  定义处，env `GRAPE_PR_CACHE_MAX_ENTRIES` 可覆盖）：
  `<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>`——与仓内既有
  4096 档位一致（6045/6048 pending-values 有同值条目），暂作临时工作值。
  来源：MR !3108 架构守护 3.0 第 6 轮复审 C-1（B2，CS4-22 引入的 LRU 容量上限）。
  定案所需证据：单进程常驻内存预算（每键开销 × 容量上限）+ 生产缓存键基数峰值
  测量；定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。

- `STATE_CACHE_MAX_ENTRIES = 4096`（`src/domains/runtime/vcs/pr_read_ledger.py:45`，
  定义处，env `GRAPE_PR_READ_LEDGER_CACHE_MAX_ENTRIES` 可覆盖）：
  `<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>`——与 pr_resync 的
  4096 档位一致，暂作临时工作值。来源：Issue #7549 PR 读台账缓存上限（B2 取证）。
  定案所需证据：单进程常驻内存预算（每键开销 × 容量上限）+ 生产缓存键基数峰值
  测量；定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。

- `NOTE_THROTTLE_MAX_ENTRIES = 4096`（`src/domains/runtime/vcs/pr_read_ledger.py:49`，
  定义处，env `GRAPE_PR_READ_LEDGER_NOTE_CACHE_MAX_ENTRIES` 可覆盖）：
  `<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>`——台账写节流表按
  稳态键基数设容量上限，暂作临时工作值。
  定案所需证据：单进程常驻内存预算（每键开销 × 容量上限）+ 生产写台账键基数峰值
  测量；定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。

- `_SCAN_TTL = 60.0`（`src/domains/runtime/engine/opencode_state_maintenance.py:95`，
  定义处）：`<undecided: 需要单进程状态库扫描耗时与调用频率测量>`——扫描结果
  进程内 TTL 缓存窗口，暂作临时工作值。
  定案所需证据：单进程状态库扫描耗时（目录/文件规模 × 单次扫描耗时）+ 指标采集
  调用频率测量；定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。
