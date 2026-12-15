# Issue #6501 待决策数值（pending-values）

落地来源：PR #3498 架构守护 B2（数值五源）整改——machine-health 概览的
dispatch_blocked 进程内 TTL 缓存新增 TTL 与条目上限两项数值，按占位法登记。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_DISPATCH_BLOCK_CACHE_TTL = 5.0`（`src/domains/runtime/routes/runtime.py`
  定义处，env `MACHINE_HEALTH_DISPATCH_CACHE_TTL` 可覆盖，=0 关闭缓存）：
  <undecided: 需要前端 machine-health 轮询刷新间隔与可接受陈旧度、单引擎
  dispatch 判定（2~3 次只读查询）耗时实测来收敛
  （TTL 过长→徽章接活状态陈旧，过短→每次轮询放大成全引擎查询）>。
  当前 5.0 秒为临时工作值。

- `_DISPATCH_BLOCK_CACHE_MAX = 1024`（同上文件定义处，env
  `MACHINE_HEALTH_DISPATCH_CACHE_MAX` 可覆盖；超限时整体清空重填）：
  <undecided: 需要单进程活跃 runtime_id 基数峰值测量来决定容量上限>。
  当前 1024 为临时工作值。