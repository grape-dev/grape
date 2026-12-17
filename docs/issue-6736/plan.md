# Plan: Issue #6736

## 实现

- `discover_backends()`：开关为真时直接返回 `[]`；开关读取统一走 `engine_select.disable_recognize_local_engine()`，不新增配置源。
- `local_discovery_bypass()`（ContextVar）：Worker 侧 `_scan_installed_cheap` / `_discover_local_runtimes` 在其内调用发现，保持 worker 自身配置驱动的行为。
- `os_adapter.is_gui_desktop_host(cli_name, cli_path)`：仅当 Windows 下 `codearts.exe` 位于码道桌面安装根（`%LOCALAPPDATA%\Programs\codearts`、`%ProgramFiles%\codearts`）时判真；`find_cli_candidates` 过滤这类宿主，避免 `shutil.which` 把 PATH 上的桌面程序当 CLI。
- `codearts_acp_capable` 在 spawn 前调用同一判定，GUI 宿主直接判不可用，不写能力缓存。
- `probe_and_persist_local_runtimes` 入口、`engine_probe._probe_loop/probe_now/probe_all_now` 入口短路，保证发现与探测都不发生。
- 独立 Worker 判定沿用 #5294 语义：本机直连行受开关约束，worker 注册路径不受影响。

## 测试

- 关闭开关时 `discover_backends` 不调用候选扫描；Worker 旁路仍枚举 descriptor。
- GUI 宿主从候选剔除、能力探测不执行；pip `Scripts\codearts.exe` 不误判。
- 本机 runtime 落库链路与手动探测在关闭时短路。