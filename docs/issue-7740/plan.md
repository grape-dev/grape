# Issue #7740 方案设计

## 钩子临时目录解析
- 先解析 `ROOT`（`git rev-parse --show-toplevel`），再按序尝试候选目录：
  `TASK_TMPDIR` → `SESSION_DIR` → `TMPDIR` → `TEMP` → `TMP` → `$ROOT/.tmp` → `$ROOT/.git`。
- 每档归一化反斜杠为 `/`、去尾斜杠（保留根路径），`mkdir -p` 初始化后用 `mktemp`（失败时
  `set -C` 唯一文件兜底）创建并写入单字节探测可写性；兜底按名称碰撞递增序号、非碰撞失败
  即判该档不可写，无固定重试次数；不可写则清理并继续下一档。
- 选中的可写目录创建唯一 stdin 暂存文件，完整写入 pre-push stdin；另建输出暂存文件供本地
  钩子证据采集（失败可退回直连执行），trap 统一清理。

## 失败处置与版本
- 全部候选不可写：stderr 输出单行结构化错误（`guard=blocked`、
  `reason=pre_push_tmpdir_unwritable`、尝试过的目录、`--no-verify` 指引），`exit 1` 阻断。
- 选定目录后 `cat` 写 stdin 失败：同样阻断并输出 `reason=pre_push_stdin_stage_failed`。
- 模板语义变更，`HOOK_TEMPLATE_VERSION` 递增为 `2028-15`，旧指纹自动重装。

## 测试
- `tests/runtime/test_issue_7740_prepush_tmpdir.py` 走真实安装钩子：平台目录自动初始化、
  Windows 反斜杠 TEMP 回退、工作树回退、stdin 完整性、守卫非零退出传播、全不可写阻断、
  mktemp 缺失与名称碰撞下的 `set -C` 兜底、旧模板重装；套件登记进 `windows-smoke.yml`
  分支守卫门禁。
- 更新 #2933 中旧「TMPDIR 不可写 fail-open」断言为全候选不可用阻断。
