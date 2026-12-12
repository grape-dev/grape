# Issue #6574 待决策数值（pending-values）

落地来源：MR !3667 架构守护复审 B2（数值五源）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `BIND_FAIL_HINT_THRESHOLD = int(os.environ.get("GRAPE_BIND_FAIL_HINT_THRESHOLD", "2") or "2")`（
  `src/domains/runtime/im/engine/replier.py`，定义处，
  env `GRAPE_BIND_FAIL_HINT_THRESHOLD` 可覆盖）：
  `<undecided: 需要用户重试行为分析确定「追加兜底提示」的最佳触发次数>`——
  连续绑定失败达到阈值时追加 /help 兜底提示，暂作临时工作值 2。
  来源：MR !3667 架构守护复审 B2（Issue #6574 绑定引导的失败提示阈值）。
  定案所需证据：用户重试行为统计 + 兜底提示有效性测量；
  定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。
