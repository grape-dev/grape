# Spec: Issue #6728 — codearts wrapper target 缺失的可诊断探活与部署自检

> 来源：Issue #6728（评论 209696280 已发布 Spec，Developability: ready）。

## 目标
- 「指令存在但 wrapper 内部 target 缺失」在探活结果里自解释：`ENGINE_WRAPPER_TARGET_MISSING` + wrapper/target 两条真实路径，不再与通用 backend degraded 混同。
- 部署/启动期自检 wrapper target 存在性，告警不阻断（与 systemd `ExecStartPre=-` 语义一致）。
- codearts 路径来源统一 `$HOME` 或显式 `CODEARTS_WRAPPER` / `CODEARTS_INSTALL_DIR`，不写死用户 home。

## In Scope
- `src/domains/runtime/engine/codearts.py`：新增 `probe_wrapper_target`；新增 `CODEARTS_INSTALL_DIR` 覆盖安装根。
- `src/domains/runtime/engine/probe_dispatch.py`：`cli_run` returncode=127 且 stderr 含 `No such file or directory` 时，仅 canonical=codearts 归类为 `ENGINE_WRAPPER_TARGET_MISSING`。
- `scripts/codearts_cli_data_provision.sh`：target 自检（告警不阻断）。
- `tests/runtime/test_issue_6728_codearts_wrapper_target.py` + CI 登记。

## Out of Scope
- 宿主侧重装 codearts 本体（仓库脚本不装引擎，#1884 口径）。
- 探活协议字段语义与 `service.py` 认领闸门逻辑不变，仅新增错误码透出。

## 验收
- wrapper target 缺失/正常/无 target 行三态各有判定与用例。
- 其他引擎 127 保持原文案。
- 仓库 codearts 相关脚本无 `/home/<user>` 硬编码（grep 自检用例）。
