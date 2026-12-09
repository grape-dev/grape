# Issue #5472 待决策数值（pending-values）

登记规则同 docs/issue-5347/pending-values.md：每条记录取值位置（文件:行）、
当前临时工作值、定案所需证据；定案后本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_BOT_WRITE_ACCESS_LEVEL = 40`（`src/domains/mgmt/user/repo_manager.py:3139`
  定义处）：
  <undecided: 需要厂商对 access_level 数字枚举的官方文档口径确认——目前
  40（maintainer）仅为社区口径的临时工程占位，官方 API 文档未明示数字
  枚举表，存厂商文档缺口；定案需以厂商文档或按 owner/maintainer 字符串
  权限位对齐>。当前 40 与 `_BOT_WRITE_ROLES`（"admin"/"maintain"/"push"）
  并用：数值线判写权限，字符串线兜底，两者任一命中即视为可写。
