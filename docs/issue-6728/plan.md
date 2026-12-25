# Plan: Issue #6728

## 判定口径（Python / bash 同源）
- wrapper 的可执行引用行 = 首条 `exec <target> ...` 行（shebang 不匹配）。target 去引号后把 `$HOME`/`${HOME}` 展开为真实 home，再判 `isfile ∧ -x`。
- 状态：`ok` / `missing_target` / `no_target_line`（wrapper 文件本身缺失 → `missing`）。
- `CODEARTS_WRAPPER` 覆盖语义沿用 #5370；新增 `CODEARTS_INSTALL_DIR` 覆盖 `~/.codeartsdoer` 安装根（wrapper_path 默认值与 bash 侧同口径）。

## 改动
1. `codearts.py`：`codearts_install_dir()` + `probe_wrapper_target(path="")`。
2. `probe_dispatch.py`：cli_run 失败分支（returncode==127 ∧ stderr 含 `No such file or directory` ∧ engine_name=="codearts"）→ 解析实际执行的 wrapper（cmd[0] 或 `shutil.which`），`missing_target` 时返回 `ENGINE_WRAPPER_TARGET_MISSING wrapper=... target=...`；解析不到实际文件则保持原文案（不误归类）。
3. `codearts_cli_data_provision.sh`：`_codearts_wrapper_target_state`（与 Python 同口径）+ `provision_codearts_cli_data_default` 顶部自检，命中 `missing_target` 打 `ENGINE_WRAPPER_TARGET_MISSING wrapper=... target=...` 告警，不改退出码（回滚开关下同样告警）。
4. 测试：`tests/runtime/test_issue_6728_codearts_wrapper_target.py`（三态 + $HOME 展开 + CODEARTS_WRAPPER/CODEARTS_INSTALL_DIR 覆盖 + dispatch 归类/不误伤 + 脚本告警 + grep 无 home 硬编码）。
5. CI：`.github/workflows/lint.yml` 登记新用例。

## 测试 seam
- Python：`probe_wrapper_target` / `probe_deep`（cli_run 失败分支，monkeypatch subprocess.run）。
- bash：子进程直接执行 provisioning 脚本（与 #5370 用例同 harness）。
