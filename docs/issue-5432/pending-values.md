# Issue #5432 待决策数值（pending-values）

落地来源：MR !3432 架构守护 B2 数值门禁（生命周期事件表 detail 保留长度与读端点分页
上限）。登记规则同 docs/issue-5490/pending-values.md：记录取值位置、当前临时工作值、
定案所需证据；定案后本节保留定案记录，代码注释同步更新。

当前四个值都可由环境变量覆盖（`_env_int` 回落默认），改值不改代码：

## 待决策数值

- `_LIFECYCLE_DETAIL_MAX = 1000`（`src/domains/runtime/agents/sandbox/lifecycle_events.py`，
  落库前 `detail` 截断上限，env `GRAPE_LIFECYCLE_DETAIL_MAX`）：
  <undecided: 需要线上生命周期事件 detail 正文字节数分布（p95）实测来收敛。
  上限之下不截断，超限静默截断——截断后事件详情看不见被截掉的尾部，
  与 #5281 复审 F5「截断必须留痕」同类，定案时一并决定是否加截断标记>。
  当前 1000 为临时工程占位。
- `_LIFECYCLE_READ_DEFAULT = 100`（同文件，读端点默认返回条数，env
  `GRAPE_LIFECYCLE_READ_DEFAULT`）：
  <undecided: 需要该查询面的单次调用返回量需求实测（谁在读、一次看多少条）>。
  当前 100 为临时工程占位。
- `_LIFECYCLE_READ_MAX = 1000`（同文件，读端点条数上限，env
  `GRAPE_LIFECYCLE_READ_MAX`）：
  <undecided: 需要分页需求实测——若存在跨天对账式的全量遍历，上限之外必须给游标
  分页；若无此类调用方，上限即终值>。当前 1000 为临时工程占位。

## 连带未定项

- 读端点吞吐与时延（A3/A4）：缺该查询面的 tps 与 p95 时延测量。低频排障查询面，
  定案前按「非对外 API」登记，不承诺 50tps / 200ms。