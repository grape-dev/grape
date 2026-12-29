# Issue #8113 — 方案设计

## 校验层
- 在 `repogit.py` 新增 `_scan_gitmodules_layer` / `_init_workspace_submodules`：通过 `git config --file <path> --no-includes --list -z` 读取 `.gitmodules`（使用 Git 自身解析器，避免解析差异），提取 `submodule.<name>.url/path`。
- 逐层交替：校验当前层 → 非递归 `git submodule update --init` → 校验新落盘的下一层 `.gitmodules` → 再更新下一层；深度上限 `_SUBMODULE_MAX_DEPTH`，路径去重。
- URL 校验：`https` 白名单；拒绝控制字符、`ext::`、userinfo、非法端口；拒绝元数据/localhost host；IP 字面量及 DNS 解析结果均须为 public 地址。
- 拒绝 reason 经 `_submodule_url_label` 归一为 `scheme://host[:port]`，不拼接 userinfo、路径与查询串。
- path 校验：拒绝空/控制字符/反斜杠/绝对路径/空组件/`.`/`..`/`.git`；逐段检查符号链接；realpath 必须位于工作区内。

## Git 安全配置
- `_run_git(..., harden=True)` 用于每层子模块 init 执行路径。
- harden 模式注入：`protocol.allow=never`、`protocol.https.allow=always`、`protocol.file.allow=never`、`protocol.ext.allow=never`、`core.hooksPath=/dev/null`、`core.fsmonitor=false`，并设置 `GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`。
- 凭据：`http.<origin>/.extraHeader` 按主仓 origin scoped；无法解析 origin 时拒绝执行（fail-closed）；`clone_url_for` 仅捕获平台卡片缺失/取值错误并告警。

## 残余风险
- DNS 校验与连接期二次解析之间的 rebinding 窗口本单不闭合，见 `spec.md`「残余风险（Out of Scope）」。

## 兼容性
- `empty`/skip 策略路径保持既有行为；非 harden 调用保持原配置注入与鉴权头键名不变。
