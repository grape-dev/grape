# Issue #7080 方案设计

## 根因
漏检不在正则，而在匹配粒度：`COUNTER_RE` 里的 `\s*` 本就能跨换行，但调用方把 diff 拆成
单行文本逐行匹配，跨行定义在任何单行都不完整。

## 改法
- 新增 `added_blocks(diff_text)`：按文件、按 hunk 聚合 `src/**/*.py` 的新增行，返回文本块列表。
  聚合单位取 hunk，而不是整段 diff 或按文件整体拼接——后者会把「甲处 `Counter(` + 乙处字符串」
  连成假定义。
- `new_counter_names()` 改为对每个文本块整块 `findall`，正则与扫描范围不变。
- 删除仅有的逐行扁平视图 `added_lines()`：它的存在正是漏检来源，保留会被再次误用。

## 测试 seam
`new_counter_names(diff_text)` 是脚本对 diff 的唯一入口，跨行检测在它上面覆盖即可，无需新建 seam。

## 任务拆解
1. 先写失败用例（跨行两形态、跨文件不合并）。
2. 实现 hunk 聚合，用例转绿。
3. 仓库外构造临时 diff 做端到端复验（FAIL → OK 两态）。