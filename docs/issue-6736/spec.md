# Spec: Issue #6736 — 禁用本机引擎识别的判定早于子进程拉起，并区分 GUI 与 CLI 候选

## 目标

- 关闭本机引擎识别（`disable_recognize_local_engine=true` 或 `GRAPE_DISABLE_LOCAL_ENGINE=1`）时，服务启动、重载、定时探测在**任何本机引擎子进程被拉起之前**短路。
- 默认开启识别时，码道桌面端 `codearts.exe` 不再被当作 CLI 候选执行 `acp --help`。

## 范围

- `src/domains/runtime/agents/executor.py::discover_backends`：入口闸门。
- `src/domains/runtime/engine/os_adapter.py`：GUI 宿主识别，候选列表剔除桌面程序。
- `src/domains/runtime/agents/codearts_acp.py::codearts_acp_capable`：探测前拒绝 GUI 宿主。
- `src/domains/insight/observability/engine_probe.py`：周期与手动探测短路。
- `src/domains/mgmt/user/local_runtimes.py`：本机 runtime 发现/落库入口短路。
- 独立 Worker 的发现路径按自身配置执行，不受主控开关影响。

## 验收

- 关闭识别后，启动/重载/定时探测日志为 `Local probe loop: refreshed 0 local engine(s)`，无 `codearts.exe` 子进程，就绪检查 200。
- 独立 Worker 仍能发现并注册其本机引擎。
- 默认配置下候选扫描与能力探测均不执行 GUI 桌面程序；pip 全局脚本形态的 `codearts.exe` 仍按 CLI 识别。
- 新增用例覆盖关闭闸门、Worker 旁路、GUI/CLI 区分；现有测试通过。