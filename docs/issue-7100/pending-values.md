# Issue #7100 待决策数值（pending-values）

登记规则：五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）
均不成立时，数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。每条记录
取值位置（文件:行）、当前临时工作值、定案所需证据。

## 待决策数值

- `SEEN_FLUSH_INTERVAL_SECS`（`src/domains/runtime/im/seen_store.py`，定义处；
  WS 引擎与 legacy BotManager 共用）：当前 `3.0` 为临时工作值。
  <undecided: 需要 IM 去重落库可容忍延迟与进程崩溃丢失窗口的测量>。
  该值同时决定重复消息可容忍窗口与进程崩溃后的丢失窗口，调整前先补齐测量。