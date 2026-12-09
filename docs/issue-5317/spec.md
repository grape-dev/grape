# Issue #5317 Spec：QA 任务模板门禁入口与解释器口径

## 目标
让新派发的 QA 任务按模板即可复跑门禁，不再因入口脚本不存在或默认 Python 版本不符而误判回归。

## 现状
- QA prompt 模板硬编码 `scripts/run-checks.sh`，而 grape 仓只有 `scripts/check-all.sh`。
- 部署默认 `python3` 为 3.9，缺项目依赖；项目依赖部署 venv `/opt/grape/.venv`。
- 模板未注入 `GRAPE_PYTHON`，agent 只能自行推断替代入口/解释器。

## 期望行为
1. 模板门禁命令统一为 `scripts/check-all.sh`，不再出现 `scripts/run-checks.sh`。
2. 派发 qa 任务注入 `GRAPE_PYTHON=/opt/grape/.venv/bin/python`（可被 `GRAPE_TASK_PYTHON`/`GRAPE_PYTHON` 覆盖）。
3. 入口缺失与解释器不可用分别给出「（environment）」显式结论，不记为代码回归 finding。
4. `scripts/check-all.sh` 解释器候选补入 `/opt/grape/.venv/bin/python`。

## 验收标准
- [x] QA prompt 不再出现 `scripts/run-checks.sh`，使用 `scripts/check-all.sh`。
- [x] qa 任务 env 带 `GRAPE_PYTHON`，解释器可用。
- [x] 入口/解释器异常输出可区分显式报错。
- [x] `check-all.sh` 覆盖部署 venv 候选。

## 边界
- 仅修正后续派发模板与运行环境口径，不改写历史 Issue/QA 结论。