# Issue #4555 待决策数值（pending-values）

落地来源：MR !3485 架构守护第 1 轮 B2（Medium）超时数值 env 化 + 登记。
登记规则：每条记录取值位置（文件:函数）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- URL 兜底下载超时 `10s`（`src/domains/runtime/engine/attachment_materialize.py`
  `_download_timeout`，env `ATTACHMENT_DOWNLOAD_TIMEOUT_SECONDS` 可覆盖）：
  <undecided: 需要附件物化 URL 兜底下载（OBS 预签名）的 p50/p99 耗时实测来收敛
  （过大拖慢 worker 物化窗口，过小误降级大附件）>。当前 10s 为临时工作值。

其余数值（单文件上限 20MB `ATTACHMENT_MATERIALIZE_MAX_MB`）已随 spec 定案，不在此列。
