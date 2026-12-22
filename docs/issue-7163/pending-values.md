# Issue #7163 待决策数值（pending-values）

登记规则：每条记录取值位置、当前临时工作值、定案所需证据；定案后保留记录并同步代码注释。

## 待决策数值

- `DEFAULT_MAX_INLINE_BYTES = 1048576`（`src/domains/runtime/engine/run_input_sink.py`，
  env `RUN_INPUT_MAX_INLINE_BYTES` 可覆盖）：
  <undecided: 需要典型 run 输入大小分布（p95）与「全量副本 vs 引用解析」耗时实测来收敛
  （阈值过低会让普通输入走引用、增加读取依赖；过高会让大输入复制占用磁盘/IO）>。
  当前 1 MiB 为临时工作值。