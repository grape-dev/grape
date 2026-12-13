# Issue #6518 — check-all.sh 解释器选择与 F811 门禁环境分类

## 目标

部署 venv（可 `import fastapi`、无 ruff）下，F811 门禁不再因「工具缺失」被判为代码违规，也不再中断后续 tests/js 检查组。环境缺失与代码违规以可区分的退出码/文案报告，保留 fail-closed（环境缺失不得伪装通过，须醒目提示）。

## 现状（dev-liufei 代码事实）

- `scripts/check-all.sh` 解释器候选链仅以 `import fastapi` 探测，会选中有 fastapi 无 ruff 的部署解释器。
- F811 步骤为 `"$PY" scripts/check_f811.py || exit 1`：无退出码分类，环境性失败直断后续检查组。
- `scripts/check_f811.py` 缺 ruff 抛 `RuntimeError` → main() 返回 1，与「新增 F811 超基线」同码。

## 方案

- `check-all.sh` 解释器探测面叠加 ruff：`fastapi + ruff` 齐备者优先；无齐备者时退回 fastapi-only（其余守卫不受影响）。#6495/#3501 的公共解释器 helper 尚未合入 dev-liufei，探测逻辑暂在 check-all.sh 内自带，helper 合入后再折叠。
- `check_f811.py` 退出码契约：0=通过 / 1=F811 超基线（代码违规）/ 2=ruff 环境缺失；缺 ruff 走独立异常类型分类，文案含「环境缺失/SKIP」可区分。
- `check-all.sh` 对 F811 exit 2 记醒目 SKIP 并继续后续检查组；exit 1 仍失败中断。

## 不在范围

部署 venv 镜像/依赖预置（#5329）、F811 基线阈值口径、tests/js 全量红灯本体（#6434/#6429）。

## 验收

- 部署 venv（fastapi 有 / ruff 无）下 `bash scripts/check-all.sh` 不在 tests/js 前中断。
- F811 环境缺失与代码违规输出不同退出码/文案（2 vs 1），可被审查节点区分。
- 存在含 ruff 的解释器/PATH 时 F811 正常判定 PASS/FAIL。
- 补解释器 ruff 探测与 0/1/2 退出码分类测试，无回归。
