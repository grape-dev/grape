# Spec: Issue #7034 — agent 运行时工具链基线对齐（python3 ≥ 3.12 / grape CLI ≥ 0.3.4）

> 来源：Issue #7034 的 Spec v2（Issue Agent 发布）+ 实现期基线核对。

## Objective

让 agent 运行镜像 / worker 发行包 / worker 会话的预装工具链基线与仓库及技能要求对齐：

- 会话默认 `python3` ≥ 3.12（仓库源码使用 `dict | None` 等 PEP 604 语法）；
- 预装 grape CLI ≥ 0.3.4（issue-cli / coding-cli 的 Prerequisites 同口径）；
- 低于下限时输出固定关键字 `WARN toolchain:` 的可 grep 告警，不阻断启动；
- 把「预装清单 / 版本下限」纳入发布前回归门禁，避免基线再次漂移。

## Scope

- `src/kernel/cli_version.py`：`GRAPE_CLI_MIN_VERSION` 抬到 `(0,3,4)`，新增 `MIN_PYTHON=(3,12)`。
- `scripts/install-worker.sh`：解释器下限 3.12；离线随包 grape 轮子加下限判定并按文件安装（避开发行名不匹配）。
- `wheels/`：移除低于下限的陈旧 `grape-0.1.5` 轮子，交 `worker_package._ensure_grape_cli_wheel` 懒构建。
- `src/kernel/worker_package.py`：低于部署门的 grape 轮子不得随包下发。
- `scripts/check_grape_cli_drift.py`：import 同源常量，`--sha` 能力探测之外并行版本下限闸。
- `deploy/Dockerfile`：构建期 `python3` ≥ 3.12 自断言（warn-only）。
- `src/domains/runtime/engine/cli_version_guard.py` + `agent.py`：启动期 python 下限核对，共用 `WARN toolchain:`。
- `src/domains/runtime/pipeline/event_pipeline.py`：任务解释器解析不写死 `/opt/grape`，coding 与 qa 同口径注入。
- `scripts/check_runtime_baseline.py` + `scripts/check-all.sh`：四处下限一致性回归门禁。

## Out of Scope

- 逐单业务依赖安装（#5131 / #5417 / #6495）。
- grape-cli 仓自身实现与发版。
- Windows `install-worker.ps1` 同步（另开单）。
- 服务端进程 `src/api/version_check.py` 的 `_MIN_PYTHON`（与 worker 会话不同层）。