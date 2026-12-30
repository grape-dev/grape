# Issue #8113 — 需求规格：Worker 宿主机 submodule 执行的 .gitmodules 注入防护

## 目标
封堵 Worker 宿主机在沙箱外执行子模块初始化时，恶意 `.gitmodules` 通过协议、路径、URL 注入造成的宿主机风险与凭据越界透传。

## 范围
- `apply_workspace_submodule_strategy`（`strategy=init`）按层交替执行：校验当前层 `.gitmodules` → 非递归执行当前层 `git submodule update --init` → 校验新检出下一层 `.gitmodules` → 再进入下一层，不使用 `--recursive` 一次性批量拉取。远端交付的嵌套 `.gitmodules` 在校验前不会被拉取。
- URL 仅允许 `https`，拒绝 `file`/`ext`/相对路径及带 userinfo 的 URL；拒绝环回、链路本地、元数据及内网/保留地址，域名解析结果同样校验。
- path 必须为安全相对路径：拒绝绝对路径、`..`、`.git` 组件、符号链接及越出工作区。
- 违规 fail-closed 拒绝执行并记录告警日志；拒绝 reason 只保留安全字段（scheme/host/port），不拼接原始 URL 的 userinfo、路径与查询串。
- `_run_git` 新增 harden 模式：禁用 `protocol.allow` 仅放行 `https`，禁用 `file`/`ext`，禁用 hooks 与 fsmonitor，隔离系统/全局 git 配置；`http.extraHeader` 凭据按主仓精确 origin scoped，无法确定范围时拒绝执行。

## 数值边界与来源
- `_SUBMODULE_MAX_DEPTH = 8`：沿用仓内既有深度上限惯例（`repogit._ANCESTOR_SCAN_MAX_DEPTH`、`native_arch._SCAN_MAX_DEPTH` 取值均为 8）。
- `_SUBMODULE_REASON_MAX = 300`：沿用 repogit 既有失败原因截断长度（`[:300]`）。
- `.gitmodules` 解析超时：复用既有 `_ORIGIN_PROBE_TIMEOUT`（15s，本地 git 配置探测超时）。

## 残余风险（Out of Scope）
- DNS rebinding TOCTOU：校验期 `socket.getaddrinfo` 的解析结果在 `git submodule update` 建连时会被再次解析，攻击者可控 DNS 可在两次解析之间切到内网/元数据地址。该窗口本单不闭合，收口方案（固定解析地址或受限出网代理）随沙箱网络边界改造单独实施。本单保证校验时刻的 URL 策略与解析结果判定，连接仍走 TLS 校验。

## 验收
- `.gitmodules` 含 `file://`、`../`、内网/环回/元数据 URL、`ext::`、绝对路径、符号链接时，`apply_workspace_submodule_strategy(..., strategy="init")` 拒绝执行并返回明确原因。
- 嵌套子模块逐层校验：远端交付的嵌套 `.gitmodules` 含环回/元数据/私网地址时被拒绝，且不会发起下一层拉取；嵌套深度超限被拒绝。
- 拒绝 reason 不含 URL userinfo 与查询串凭据。
- 子模块拉取凭据仅注入主仓精确域名，不同域名子模块不携带主仓鉴权头。
- 现有测试与新增测试通过。
