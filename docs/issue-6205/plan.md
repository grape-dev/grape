# Plan: Issue #6205 — 终端安全 hook 拦截判据收窄

> 目标合入分支：`weekly-mys` | 开发分支：`feat/issue-6205`

## 技术方案

1. 新增 `cloud_cli_obfuscation.py`：
   - `CLOUD_CLI_BINARIES`：`hcloud` / `obsutil` / `koocli` / `kooli` / `hwcloud`；
   - `OBS_SUBCOMMANDS`：`obs cp/ls/rm/mv/...` 等 OBS CLI 子命令；
   - `CLOUD_CLI_INVOCATION_PATTERN`：上述命令名 + `obs <子命令>` + `obs://`
     组成的**调用形态**正则；**移除裸 `obs`**（避免 `grep obs` 误拦）。
     与 `payload_guard._EGRESS_RE` 交叉引用，一致性由回归用例看护。
   - `SHELL_EXPANSION_KINDS`：heredoc（`<<DELIM`）、单管道（`|`）、命令替换
     （`$(...)` / 反引号）、进程替换（`<(...)` / `>(...)`）。
   - `detect(command)`：两项同时命中才返回 `CloudCliObfuscation`，否则 `None`。
   - `deny_reason(command)`：返回含云 CLI 调用形态与展开触发子串的拦截文案。
2. `command_guard.py`：
   - 新增 `CloudCliObfuscationGuard`（`check` / `check_text`，命令级 ALLOW/DENY）。
   - `RegexCommandGuard` 保留既有危险命令模式；argv 只 `" ".join(cmd)` 一次，
     拼接串同时供危险模式与联合判据使用（去掉重复拼接）。
   - 明确生产接线：唯一调用点 `executor.py:2329` 传 `[backend.binary,"acp"]`
     启动 argv；本仓库无 server 侧终端命令 hook，真实误拦来自 agent 侧
     Huawei Cloud safety hook（详见 spec「真实误拦来源」）。

## 判定语义

```
cloud_cli_invocation AND shell_expansion_hit  -> DENY（reason 含触发子串）
otherwise                                     -> ALLOW
```

## 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 云 CLI 形态过宽（如裸 `obs`）误命中普通词 | Med | 只认调用形态（子命令/scheme/命令名）+ 必须同时存在 shell 展开 |
| 云 CLI 词表与 payload_guard 漂移 | Low | 交叉引用 + 用例机械校验两处判定一致 |
| 放行真实混淆 | High | 云 CLI 调用形态 + 展开任一缺失才放行；双向回归用例看护 |
| 既有危险命令能力回退 | Med | 危险模式先判定，顺序不变；补既有模式回归用例 |
| 启动 argv 误触发 | Low | 补生产同形态 `[binary,"acp"]` 用例，无展开→ALLOW |