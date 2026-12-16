# Issue #7080 Spec（开发落地版）

## 目标
修 `scripts/check_metric_collectable.py` 对跨行 `Counter(...)` 定义的漏检：新增指标写成
`Counter(` 换行后接指标名时，门禁输出「本次无新增 Counter」，新增指标绕过 collect* 口径校验。

## 现状
- `new_counter_names()` 逐行遍历 diff 新增行并 `findall`，跨行定义在任意单行都不完整 → 必然漏检。
- 复现（基线 dev-liufei，实测）：同一 diff 下旧实现识别为空，新实现识别为
  `['grape_task_redispatch_guard_total']`。

## 范围
In Scope：
- 新增行按 hunk 聚合后再匹配，覆盖 `Counter(\n "NAME")` 与 `X = Counter(\n "NAME")` 两种形态。
- 单行形态行为不变。
- 补跨行用例 + 文件边界不跨越用例。

Out of Scope：
- 不重构门禁脚本结构，不改 collect* 口径规则，不改扫描范围（仍只取 `src/**/*.py` 的 `+` 行）。

## 验收
- [x] 跨行 `Counter` 定义被识别为新增，并按 collect* 口径校验（无样本 → FAIL/rc=1）。
- [x] collect* 内有样本 → OK/rc=0。
- [x] 单行定义识别无回归。
- [x] `pytest tests/scripts/test_check_metric_collectable.py` 全绿。

## 风险
跨行拼接只能发生在单个 hunk 内：按文件或整段 diff 拼接会把不同位置的新增行连成假定义，
故聚合单位取 hunk。