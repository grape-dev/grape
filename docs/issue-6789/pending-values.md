# Issue #6789 待决策数值（pending-values）

落地来源：MR !3795 架构自报 B2（Critical）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_terminal_writeback_retry_attempts() → 3`（`src/domains/runtime/engine/service.py`，
  定义处，env `GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS` 可覆盖）：
  <undecided: 需要 DB 锁持有时长分布实测来收敛
  （次数过多放大锁竞争，过少漏掉瞬时锁释放）>。当前 3 为临时工作值。

- `_terminal_writeback_retry_delay() base → 1.0`（同上文件，
  env `GRAPE_TERMINAL_WRITEBACK_RETRY_DELAY_S` 可覆盖，下限 0.0）：
  <undecided: 需要 DB 锁恢复时间分布实测来收敛退避梯度
  （基数过短撞同一锁窗口，过长拖慢终态收敛）>。当前 1.0 为临时工作值。

- `time.sleep(0.01 * (2 ** _attempt))`（`src/domains/runtime/engine/service.py:8180`，
  task_messages seq 撞号退避，无 env 覆盖，内联退避）：
  <undecided: 需要 seq 撞号频率与持续时间分布实测来收敛基数
  （过短撞同一并发窗口，过长拖慢消息落库）>。当前 0.01 为临时工作值。

## 五源注释对照

每条待决策数值在代码定义处均带五源注释块，结构为：
1. 取值来源——本批新增 / 既有配置迁移
2. 上游约束——是否透传上游参数
3. 影响面——该数值控制的运行时行为窗口
4. 回退路径——env 覆盖变量名
5. 定案证据——<undecided: 需要什么实测来收敛>
