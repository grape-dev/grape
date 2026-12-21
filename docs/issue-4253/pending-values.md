# Issue #4253 决策记录（pending-values）

## 已定案

- API Key 默认有效期：**90 天**（`src/api/frontend/app/src/views/AccountView.vue`
  `newKeyValidity = ref('90')`）。业务要求（2026-12-21 确认）；原分支新增的 80 天档位
  已一并移除（模板选项与 shell locales `validity_80` 均已删除），下拉选项为：
  当天 / 30 / 90 / 180 / 365 / 永久。
- 存量 API Key 有效期：**永久**。`api_tokens.valid_until` 为可空列（迁移
  `202612160005 api-tokens-valid-until-v1` 只加列，默认 NULL，无回填 UPDATE），
  存量行保持 NULL；`api_key_expired(None)` 为 False，列表接口状态为 `permanent`，
  前端按 `status === 'permanent'` 展示「永久」。本次调整只改新建默认值，不回溯存量。

## 说明

- 本文件用于登记该需求下的非来源数值与定案结果；定案后保留记录，代码注释同步更新。
