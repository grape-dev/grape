# Issue #7358 待决策数值（pending-values）

落地来源：MR !4448 第 1 轮架构自报 B2（Critical）占位法整改——原生二进制
架构预检（`src/domains/runtime/engine/native_arch.py`）3 个扫描上限无五源。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `iter_native_binaries max_depth = 8`（`src/domains/runtime/engine/native_arch.py`
  `_SCAN_MAX_DEPTH`，env `GRAPE_NATIVE_ARCH_SCAN_MAX_DEPTH` 可覆盖）：
  <undecided: 需要 puppeteer/playwright 缓存目录实际深度分布实测来收敛
  （过大扫描耗时放大，过小深嵌套缓存漏检）>。当前 8 为临时工作值。

- `iter_native_binaries max_dirs = 4000`（同上 `_SCAN_MAX_DIRS`，env
  `GRAPE_NATIVE_ARCH_SCAN_MAX_DIRS` 可覆盖）：
  <undecided: 需要 node_modules 剪枝后实际目录规模分布实测来收敛
  （过大预检耗时失控，过小剪枝后仍超限漏检）>。当前 4000 为临时工作值。

- `iter_native_binaries max_files = 256`（同上 `_SCAN_MAX_FILES`，env
  `GRAPE_NATIVE_ARCH_SCAN_MAX_FILES` 可覆盖）：
  <undecided: 需要真实缓存中浏览器类二进制数量分布实测来收敛
  （过大校验耗时放大，过小多版本缓存尾部漏检）>。当前 256 为临时工作值。
