# Spec: Issue #6205 — 终端安全 hook 拦截判据收窄（云 CLI 特征串 + 可疑 shell 展开联合判定）

> 目标合入分支：`weekly-mys` | 开发分支：`feat/issue-6205`
> 来源：Issue #6205（user feedback 27509，qa Agent 反馈）

## Objective

把命令安全判据收窄为**联合判定**：仅当命令**同时**命中云 CLI **调用形态**
（`hcloud` / `obsutil` / `obs cp/ls/rm…` / `obs://` 等）**且**存在可疑 shell
展开（heredoc / 管道 / 命令替换）时才拦截。纯本地 `jq` / `python3` 命令中的
heredoc、管道、命令替换一律放行；裸词 `obs`（检索词、heredoc 正文）不算云 CLI
调用。拦截文案必须包含命中的触发子串。

## 真实误拦来源（QA 复审 Required B 调查结论）

- 上报的拦截文案 `obfuscated cloud CLI invocation (shell expansion inside the
  command)` 在本仓库 base 历史、部署源码与 sandbox 配置中均不存在；base 的
  `RegexCommandGuard` 只有 `_DANGEROUS_PATTERNS`，从无「shell 展开即拦」判据。
- 本仓库服务端唯一的命令预检是 `PolicyManager.check_command`，仅在 ACP 启动
  argv `[backend.binary, "acp"]`（`executor.py:_run_cloud_sandbox`）上调用；
  `bootstrap.py` 注入的 `RegexCommandGuard` 同源。server 侧没有拦截 agent 内部
  终端命令的 hook，agent 的 bash 工具命令由 opencode/hwcloud 引擎在沙箱内自行
  执行。
- 因此上报误拦来自 **agent 运行时侧的 Huawei Cloud safety hook**（不在本仓库），
  本 PR 的判据是**可复用的命令文本谓词**：修正其过宽/误拦形态（裸 `obs`），
  供真实命令预检处复用；若要彻底修复上报 hook，需在对应 agent 侧组件落地。

## 现状

- QA 复审期间两次 terminal 调用被阻断，命令是普通取证（`python3` heredoc、
  `jq` 管道、命令替换），与华为云无关。
- 旧 hook 判据只看 shell 展开，未与云 CLI 特征串联合判定，故误报。
- 影响：QA 取证被误拦，审查流程需绕道或失败。

## 期望行为

- 非云命令 + shell 展开 → 放行（ALLOW），含裸词 `obs` 的检索/heredoc 正文。
- 云 CLI **调用形态** + shell 展开 → 拦截（DENY）。
- 拦截原因为可读文案，包含云 CLI 调用形态与 shell 展开触发子串。

## 验收标准

- [ ] 含 heredoc / 管道 / 命令替换但无云 CLI 调用形态的普通命令不再被拦截；
      `grep -R obs docs/ | head`、heredoc 正文含 `obs` 均放行。
- [ ] 同时含云 CLI 调用形态（`hcloud` / `obsutil` / `obs cp` / `obs://` 等）与
      可疑 shell 展开的命令仍被正确拦截。
- [ ] 回归测试覆盖「非云命令 + shell 展开」误报场景与「云命令 + shell 展开」
      正拦场景，并补生产同形态 `[binary,"acp"]` 用例。
- [ ] 误报文案包含触发子串，可复现定位。
- [ ] 云 CLI 调用形态与 `payload_guard._EGRESS_RE` 交叉引用、由用例看护不漂移。

## 范围

- `src/domains/runtime/agents/policy/guard/cloud_cli_obfuscation.py`：联合判据
  与拦截文案。
- `src/domains/runtime/agents/policy/guard/command_guard.py`：命令预检接入。
- 对应回归测试。
- 不涉及权限、平台数据、凭据访问或命令执行语义。