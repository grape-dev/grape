# Issue #6564 待决策数值（pending-values）

落地来源：MR !3667 架构守护复审 B2（数值五源）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `MAX_ENGINES = _env_int("GRAPE_FAILURE_INFO_MAX_ENGINES", 50)`（
  `src/domains/runtime/agents/failure_info.py`，定义处，
  env `GRAPE_FAILURE_INFO_MAX_ENGINES` 可覆盖）：
  `<undecided: 需要生产环境单事件引擎数峰值测量>`——逐引擎失败诊断的引擎数上限，
  暂作临时工作值 50。
  来源：MR !3667 架构守护复审 B2（Issue #6564 验收 c 引入的引擎数上限）。
  定案所需证据：生产环境单事件引擎数峰值统计 + 可读性评估；
  定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。
