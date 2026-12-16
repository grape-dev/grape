# Plan: Issue #7034 — 工具链基线对齐

单一事实源 + 多入口覆盖 + 一条回归门禁，禁止任何入口二次实现阈值。

| 入口 | 落点 | 改动 |
|---|---|---|
| 版本常量单一事实源 | `src/kernel/cli_version.py` | `GRAPE_CLI_MIN_VERSION=(0,3,4)`、`MIN_PYTHON=(3,12)` |
| 打包/随包轮子 | `src/kernel/worker_package.py` | 重建前清旧轮子；构建后删除低于部署门轮子 |
| 安装期解释器探测 | `scripts/install-worker.sh` | `pick_python` / `_venv_python_ok` / 文案下限 3.12 |
| 安装期 CLI 安装 | `scripts/install-worker.sh` §4.5 | 轮子版本闸 + 按文件安装，低版告警回落在线 |
| 随包轮子实体 | `wheels/` | 移除 `grape-0.1.5`，交懒构建 |
| drift 门禁 | `scripts/check_grape_cli_drift.py` | import 常量 + 版本闸 |
| 镜像构建期 | `deploy/Dockerfile` | 仅 `python3` 下限自断言（warn-only） |
| 启动自检 | `cli_version_guard.py` / `agent.py` | python 下限 + 共用 `WARN toolchain:` |
| 任务解释器注入 | `event_pipeline.py` | 显式 env → 安装目录 venv → 默认 venv；覆盖 coding |
| 回归门禁 | `scripts/check_runtime_baseline.py` + `check-all.sh` | 四处下限一致，非 0 退出 |

## 关键决策

- 常量落 `src/kernel/cli_version.py`，复用既有 `parse_version/version_below/format_version`。
- 安装脚本无法 import Python，其字面量由 `check_runtime_baseline.py` 与 Python 常量双向对齐。
- 低于下限只告警不阻断（沿用 worker「降级不静默」风格）。
- 镜像内无 CLI 安装层，故 Dockerfile 只断言 python，CLI 下限由轮子/安装段承载。
- 3.12 的依据是预装产物（随包 standalone 解释器 + cp312 依赖轮子 + `python:3.12-slim` 镜像），
  与 `requires-python >=3.10`（源码兼容轴）分别治理；不抬后者。

## 测试 seam

- `cli_version_guard.python_floor_hint` / `check(python_version=...)`：未知不判定，低于下限告警。
- `check_grape_cli_drift.version_gate`：`pass` / `skip` / `fail` 三态。
- `worker_package._below_floor_grape_wheels`：低于部署门的随包轮子清单。