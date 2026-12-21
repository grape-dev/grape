# Spec: Issue #7158 — 云沙箱引擎启动失败的可归因化与 `-` 开头 prompt 的 argv 归一

> 来源：Issue #7158 评论中的 Issue Agent Spec v1（评级 ready / P1）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
`opencode run` 的 message 为空时只打印 usage 并 exit=1。seq=265421（88-sandbox，QA 任务）命中该签名，
任务 5.5s 内由 `sandbox_created` 直接转 failed，失败原因只剩 CLI usage 文本。要让这条失败可归因：
沙箱实际执行的是哪份 wrapper、引擎收到的是什么 argv、prompt 是否在交付环节丢失。

## 根因
1. **执行面与代码面分离**：wrapper 由 worker 在任务启动时以 `/tmp/<name>` 写入沙箱，内容是 worker
   自身代码树的那一份。dev 已有 stdin 修法（#6738），但设备上跑的是发布版本——发布未覆盖该修法时，
   旧 wrapper 仍把 prompt 拼进 `opencode run` argv，yargs 把首字符为 `-` 的 Markdown 列表当未知选项，
   message 落空 → usage / exit=1。平台侧无从判断跑的是哪一版。
2. **非 PTY 云链静默丢 prompt**：CubeSandbox 的 `commands.run` 无 stdin 通道（`send_stdin` 空实现），
   `prompt_via_stdin` 引擎在非 PTY 分支把 prompt 交给 `handle.send_stdin` 即丢失，引擎随后以同一条
   usage 文本退出——与根因 1 的签名无法区分。
3. **argv 直传面**：hermes（`-z`/`chat -q` 的选项值）与 codearts（`run` 的尾随位置参数）仍把 prompt
   放进 argv；首字符为 `-` 时 argparse / yargs 都按选项解析，任务启动即失败。

## 期望行为
1. wrapper 在启动引擎前上报自身与公共模块的内容指纹（NDJSON `wrapper_start` 事件）；平台核对沙箱
   执行的是不是本次写入的那份，不一致或未上报时显式报出并进 task_errors，不再只剩 usage 文本。
2. 引擎非零退出时 task_errors 带脱敏后的 argv（prompt 只留首段）；云链由 wrapper 上报，本机链由
   executor 上报。
3. 首字符为 `-` 的 prompt 在 hermes / codearts 走归一形态（选项值用 `-o=PROMPT`，位置参数置于 `--`
   之后）；opencode 不进 argv（stdin）。
4. 非 PTY 云链遇到「引擎要 stdin、平台未声明 `interactive_stdin` 能力」时以明确错误收口，不再静默丢
   prompt。

## 范围
- In：`agents/sandbox/wrappers/_ndjson_common.py`、`opencode_wrapper.py`、`codearts_wrapper.py`；
  `agents/sandbox/wrapper_identity.py`（新增）；`agents/executor.py`（本机 argv 取证、PTY 身份自检、
  非 PTY 收口）；`sandbox/backends/cloud_base.py` + `cubesandbox.py` + `devbox.py`（命令通道 stdin
  能力位：基类不声明 `interactive_stdin`，由实现方按实际 `send_stdin` 覆写 `capabilities` 声明；
  `cubesandbox` 不声明，其非 PTY 链的 stdin 交付按缺能力显式失败）；`engine/prompt_argv.py`（新增）、
  `engine/hermes.py`、`engine/codearts.py`。
- Out：沙箱建箱/物化链路、其他 provider 的模板发布流程、`acp_wrapper.py`（hermes ACP 的 prompt 走
  JSON-RPC 帧，不进 argv）。`codearts_wrapper.py` 的改动随 codearts 引擎声明 `pty_wrapper_name()`
  后生效；当前唯一声明该入口的引擎是 opencode，故沙箱侧 codearts 形态暂无引擎消费。

## 验收标准
- [ ] 88-sandbox 上以 seq=265421 同构 prompt（首字符 `-`）启动不再因 argv 解析 exit=1；沙箱执行旧版
      wrapper 时启动自检显式报出，而不是静默 5s 失败；
- [ ] 云链与本地链各自回归可区分「argv 直传」与「stdin」两条路径；
- [ ] 引擎非零退出时 task_errors 含脱敏 argv；
- [ ] hermes / opencode / codearts 三类引擎对 `-` 开头 prompt 的归一路径均有覆盖。