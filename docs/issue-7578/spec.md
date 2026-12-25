# Spec: Issue #7578 — PR 门禁 make test 改由依赖清单驱动预检

> This doc contains no real IP, domain, password, account or token.
>
> 完整需求与验收以 Issue #7578 正文及 Spec 评论为准；本文记录实现基线。
> 目标分支：`dev-liufei`；派发快照 `4bca48e91c`（与开发分支基线一致）。

## 问题

审查环境按「一条 `pip` 命令」装依赖，装到哪算哪。某次 `cubesandbox` 缺席时，
`tests/runtime/test_issue_5009_health_check_reason.py` 在**模块层** `from cubesandbox import ApiError`
——pytest 收集阶段直接 ImportError、rc=2 整轮 `Interrupted`：该 PR 的门禁结果与其余用例全部丢失，
运维也不知道该补哪个包（报错只点名一个模块，不是清单缺口）。

## 口径（不变）

- 依赖声明的权威仍是 `pyproject.toml` 与 `requirements-worker.txt`；不新增第四份期望清单。
- 可选 SDK（沙箱平台 SDK 等）缺席只应让**相关用例 skipped**，不得阻断整体收集。
- `scripts/install-worker.sh` 的 `WORKER_DEPS` 已含 `cubesandbox` / `devbox-sdk`，本次不改它的清单，
  只加一致性断言防「pyproject 加了、bash 没跟上」的回归（2026-11-10 / 12-03 两次同形事故）。

## 范围

- In：`scripts/check_declared_deps.py`（清单派生 + 分发包名→import 名映射 + 缺失判定 + pip 建议 +
  安装脚本一致性断言）；`scripts/doctor.py::check_core_deps` 改清单驱动（保留硬列表兜底）；
  `scripts/check-all.sh` 接入预检（缺失即非零）；`tests/runtime/` 可选 SDK 模块级 import 改
  `pytest.importorskip`；新增清单解析/缺失判定用例。
- Out：审查环境构建入口（部署侧构建，不在本仓）；实际环境安装（运维按同一清单执行）；
  `requirements.txt` / `requirements-worker.txt` / `WORKER_DEPS` 的内容调整。

## 验收

1. 缺 `cubesandbox` 时预检非零退出，并打印「缺失清单 + pip 安装建议」。
2. `make test` 不再整体 `Interrupted`：可选 SDK 缺席的相关用例 skipped，其余正常收集运行。
3. 被审 head 复跑无收集级 ImportError。
4. 现有测试通过（`pytest tests/scripts`、`tests/runtime/test_issue_5009_*`、`tests/kernel` 依赖清单用例）。