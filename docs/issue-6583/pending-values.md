# Issue #6583 待决策数值（pending-values）

落地来源：MR !3671 第 1 轮架构自报 B2（Critical）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `DEFAULT_MAX_RETRIES = 2`（`src/domains/runtime/pipeline/dispatch_closure.py`，
  定义处，env `MAX_RETRIES` 可覆盖）：
  <undecided: 需要 infra 失败重派成功率与耗时分布实测来收敛
  （次数过多放大无效重派负载，过少漏掉瞬时 infra 恢复）>。当前 2 为临时工作值。

- `DEFAULT_RETRY_DELAYS = (30, 120)`（同上定义处，env `RETRY_DELAYS_SECONDS`
  可覆盖）：
  <undecided: 需要 infra 失败恢复时间分布（p50/p99）实测来收敛退避梯度
  （首段过短撞同一故障窗口，末段过长拖慢整体收敛）>。当前 (30, 120) 为临时工作值。

- `LAST_OK_REFRESH_SECONDS = 300.0`（`src/domains/runtime/im/channel_health.py`，
  定义处，env `LAST_OK_REFRESH_SECONDS` 可覆盖）：
  <undecided: 需要轮询频率与可用性判定延迟容忍度实测来收敛
  （间隔过大可用性陈旧窗口拉长，过小写库压力放大）>。当前 300.0 为临时工作值。

## 五源注释对照

每条待决策数值在代码定义处均带五源注释块，结构为：
1. 取值来源——本批新增 / 既有配置迁移
2. 上游约束——是否透传上游参数
3. 影响面——该数值控制的运行时行为窗口
4. 回退路径——env 覆盖变量名
5. 定案证据——<undecided: 需要什么实测来收敛>
