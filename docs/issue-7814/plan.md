# Plan: bwrap 三态探测与自动升级路径对齐

> 行号随换基漂移，复核以符号为准。

## 根因

`scripts/install-worker.sh` 的 `_bwrap_ok`（L1260-1262）把“程序缺失”和“程序存在但探测失败”混为同一失败结果，`install_bwrap` 随即进入 root 包管理器安装分支。自动升级 `src/domains/runtime/engine/agent.py::_perform_upgrade`（L7145，重启安装器调用在 L7218）会重新执行该脚本，因此升级窗口内也可能触发系统包安装。

## 方案

### 1. 安装器三态探测

在 `scripts/install-worker.sh` §5.5 中：

- `_bwrap_detect`（L1259）：先 `command -v bwrap`；不存在置 `missing`，存在则执行隔离探测并把 stderr 收入诊断变量；成功置 `usable`，失败置 `present-but-limited`。
- `_bwrap_install_package`（L1271）：按 apt-get → dnf → yum 顺序选择可用包管理器安装 bubblewrap，安装后仅在 bwrap 存在时执行 `chmod u+s /usr/bin/bwrap` 与 `dpkg-statoverride`。
- `install_bwrap`（L1290）：`usable` 跳过；`present-but-limited` 打印状态、诊断与处理方式后直接返回，不触碰包管理器与权限；`missing` 下 root 模式安装，非 root 模式打印提示；沙箱模式继续由调用点跳过。
- 保留 `# ===== 5.5 安装 bwrap` 分节标记，避免破坏既有切片测试。

### 2. 自动升级路径核对

核对 `src/domains/runtime/engine/agent.py::_perform_upgrade`（L7145）：

- Linux 自动升级通过 `bash tmp_script --server ... [--dir ...] [--device ...]` 复用下载的安装器（L7218）。
- 环境变量为 `strip_keyring_local_admin_env()` 加 `TOKEN`（L7199-7200），不覆盖 `ROOT_MODE`、`PATH` 或 bwrap 探测输入。
- 升级重新执行安装器时，已有 bwrap 由新三态逻辑识别为 `usable` 或 `present-but-limited`，不会调用包管理器或修改权限；`missing` 时按安装授权处理。
- 结论：无需在 `agent.py` 增加额外分支或强制重装标记，行为通过安装器三态语义对齐；在方案与测试中记录核对结论即可。

### 3. 回归测试

新增 `tests/runtime/test_install_worker_bwrap_tristate.py`，从 `scripts/install-worker.sh` 原样抽取 §5.5 代码块，在隔离 PATH 下用替身命令记录调用：

- 已有可用 × 首次/重复升级：零包管理器、零属性修改。
- 已有受限（root/非 root）× 首次/重复升级：零包管理器、零属性修改，保留 bwrap 文件与权限，保留诊断与处理方式。
- 缺失 root × apt-get/dnf/yum：首次执行安装并修改权限，重复执行识别为可用并零重复安装。
- 非管理员缺失：零安装、零属性修改，保留提示。
- 远端沙箱（缺失/可用/受限）：零命令调用。
- 无包管理器时可执行权限修改调用数为零。

## 验证

```bash
bash -n scripts/install-worker.sh
env -u PYTHONPATH /opt/grape/.venv/bin/python3 -m pytest -q tests/runtime/test_install_worker_bwrap_tristate.py
env -u PYTHONPATH /opt/grape/.venv/bin/python3 -m pytest -q tests/runtime/test_worker_install_ux.py tests/runtime/test_worker_auto_upgrade.py
```

新增用例 11 项通过。既有测试中两处失败经核对为基线存量：`test_worker_install_ux.py::test_sh_no_engine_install_traces` 命中基线脚本既有 `--engine` 文档串；`test_worker_auto_upgrade.py::test_heartbeat_failure_triggers_version_check_via_latest_version` 为基线时序不稳定，且与本次改动无关。
