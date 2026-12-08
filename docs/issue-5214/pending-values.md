# Issue #5214 待决策数值（pending-values）

落地来源：MR !3138 第 1 轮线上清单 B2（占位法）+ C1（加密）整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。
注：附件特性已拆至 `src/domains/runtime/routes/chat_files.py`（A8），本清单
数值全部位于该文件定义处。

## 待决策数值

- `CHAT_FILE_MAX_BYTES = 5MB`（env `GRAPE_CHAT_FILE_MAX_BYTES` 可覆盖）：
  <undecided: 需要真实附件体积分布实测（p99 体积 × 附件数上限的内存峰值）>。
  当前 5MB 为临时工作值。

- `CHAT_FILE_MAX_COUNT = 5`（env `GRAPE_CHAT_FILE_MAX_COUNT` 可覆盖）：
  <undecided: 需要单条消息附件数量分布实测（× CHAT_FILE_MAX_BYTES 决定峰值内存）>。
  当前 5 为临时工作值。

- `CHAT_XLSX_MAX_ROWS = 200` / `CHAT_XLSX_MAX_COLS = 30` / `CHAT_TEXT_MAX_CHARS = 8000`
  （env `GRAPE_CHAT_XLSX_MAX_ROWS` / `GRAPE_CHAT_XLSX_MAX_COLS` /
  `GRAPE_CHAT_TEXT_MAX_CHARS` 可覆盖）：
  <undecided: 需要 xlsx 解析耗时与注入 prompt 的 token 占用实测
  （过大→prompt 膨胀/超时，过小→内容截断丢信息）>。200/30/8000 为临时工作值。

- `CHAT_FILE_CACHE_MAX_AGE = 86400`（env `GRAPE_CHAT_FILE_CACHE_MAX_AGE` 可覆盖，
  serve 响应 Cache-Control max-age）：
  <undecided: 需要附件变更/重新上传频率实测（过长→同名对象更新后客户端拿旧缓存）>。
  当前 86400 为临时工作值。

## C1（加密）待决策项

- 应用层 AES-GCM-256 已落地（密文带 `ENC1` 前缀）：key 来自 env
  `GRAPE_CHAT_FILE_ENC_KEY`（hex/base64 32 字节）；未配置时在存储根生成
  `.enc_key`（0600，单机语义）。
  <undecided: 多实例/OBS 部署的密钥分发与轮换方案（KMS/共享 env secret）、
  旧明文对象迁移策略，需要部署拓扑确认后定案>。
