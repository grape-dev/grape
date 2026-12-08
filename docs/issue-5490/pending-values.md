# Issue #5490 待决策数值（pending-values）

> 存档说明：本文引用的 `handoff_autocompensate.py` 与 `_DISPATCH_TIMEOUT_SEC` 已由 PR #3304 移除，仅作历史记录。


落地来源：PR #3058 架构守护第 10/11 轮 B2 Critical——「待定数值以生效默认落库 +
上界同为无来源数值」。登记规则同 docs/issue-5347/pending-values.md：每条记录
取值位置（文件:行）、当前临时工作值、定案所需证据；定案后本节保留定案记录，
代码注释同步更新。

## 待决策数值

- `PLUGIN_LIST_MAX = 20`（`src/domains/runtime/engine/plugin_state.py`，
  `PLUGIN_LIST_MAX` 定义处）：
  <undecided: 需要插件清单条目规模分布（P95/最大值）与 Prompt 预算测量>。
  当前 20 为临时工程占位（Spec Risks「防 Prompt 膨胀」定性约束的量化占位，
  非 measured 值）。
- `PLUGIN_LIST_MAX` 上界 `maximum=200`（同上定义处）：
  <undecided: 同上分布测量的尾部——上界应取「测得 P95 的合理余量」而非
  工程占位；当前 200 为临时上界（防 Prompt 膨胀防护被调到失效量级）>。
- `_CAP_CACHE_TTL = 60`（`src/domains/runtime/engine/plugin_state.py`，
  `_CAP_CACHE_TTL` 定义处）：
  <undecided: 需要跨域能力缓存命中率与「停用立即生效」陈旧容忍度测量
  （两端折中：TTL 越长查询频度越低，停用生效窗口越长）>。
  当前 60 为临时工程折中（非 measured 值）。
- `_CAP_CACHE_TTL` 上界 `maximum=600`（同上定义处）：
  <undecided: 同上陈旧容忍度的上限侧——上界应取「停用生效语义可容忍的最大
  陈旧窗口」；当前 600s 为临时上界（防「停用立即生效」退化成十分钟级）>。

## 代登记（归属其它 issue / PR 面）

- `_DISPATCH_TIMEOUT_SEC = 30`（`src/domains/runtime/handoff_autocompensate.py`，
  归属 Issue #5484 自动补派）：
  <undecided: 需 a2a 派发端到端 P99 实测>。当前 30 为工程临时上限（超时语义=
  按失败记账并告警）；其派生 `_CLAIM_TTL_SEC = 4 * _DISPATCH_TIMEOUT_SEC`
  的 4x 余量同属工程占位，随本项一并定值。
