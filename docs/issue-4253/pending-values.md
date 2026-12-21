# Issue #4253 待决策数值（pending-values）

## 已定案

- API Key 默认有效期：**90 天**（`src/api/frontend/app/src/views/AccountView.vue`
  `newKeyValidity = ref('90')`）。业务要求（2026-12-21 确认）；原分支新增的 80 天档位
  已一并移除，下拉选项为：当天 / 30 / 90 / 180 / 365 / 永久。

## 说明

- 本文件用于登记该需求下的非来源数值与定案结果；定案后保留记录，代码注释同步更新。
