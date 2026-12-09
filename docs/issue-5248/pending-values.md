# Issue #5248 待决策数值（pending-values）

落地来源：MR !3138 第 1 轮线上清单 B2（占位法）整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_SESSION_TOKEN_RENEW_WINDOW = 900`（`src/domains/runtime/engine/service.py`，
  定义处，env `GRAPE_SESSION_TOKEN_RENEW_WINDOW` 可覆盖）：
  <undecided: 需要任务执行时长 p99 与会话 token TTL 的余量实测
  （窗口过小→长任务仍会在 TTL 边界 401，过大→token 被过早轮换浪费配额）>。
  当前 900 为临时工作值。
