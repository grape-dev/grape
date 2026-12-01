# Issue #5054 需求文档：长命令 stdout 尾部回显与结构化结果

## 目标

编码 Agent 通过 hwcloud 会话执行长命令（`git push` / `pytest` / 安装类命令）后，
无需翻 `/tmp` 日志或反查远端即可判读结果：会话包装层回显 stdout/stderr 尾部 N 行、
打印日志路径与退出码，并补充结构化字段 `{exit_code, stdout_tail, log_path}`。

## 现状

hwcloud CLI（openagent-go）的 shell 工具命令超过等待阈值（默认 30s）会被后台化，
返回 `[process: <id>] PID ... — running/exited` 快照与 `── output files ──` 三条
落盘路径（`stdout.log` / `stderr.log` / `exit.code`）。grape 侧仅把快照原样透出，
调用方仍要自行读日志确认结果；任务 #5048 需 `git ls-remote` 反查才确认推送成功。

## 范围

### In Scope
- hwcloud ACP 包装层（`hwcloud_acp.py` / `acp_client.py`）对进程快照追加
  stdout/stderr 尾部 N 行（`HWCLOUD_OUTPUT_TAIL_LINES`，默认 20）、日志路径与退出码。
- 工具结果补充结构化 `{exit_code, stdout_tail, stderr_tail, log_path}`：
  写入 `tool_finish` 事件与 `done.process_results`，供上层归档直接判读。
- 原样透传开关：命令含 `--no-wrap` 或全局 `HWCLOUD_SESSION_NO_WRAP=1` 时不做装饰，
  输出原样透传。
- `TaskResourceStack` 提供尾部回读接口（`track_process_output` / `read_process_output`）。

### Out of Scope
- 不改命令业务逻辑与 Agent 调度/派发规则。
- 不改 `/tmp/hwcloud/sess-*/proc-*/stdout.log` 落盘格式（仅回读，不重写）。
- 不改 openagent-go（外部仓）shell 工具的等待阈值语义。

## 验收

- 长命令进程快照经包装层后，可看到 stdout/stderr 尾部 N 行、`[exit code: N]`、`[log: <path>]`；
- `tool_finish` / `done.process_results` 携带 `{exit_code, stdout_tail, log_path}`；
- `--no-wrap` / `HWCLOUD_SESSION_NO_WRAP=1` 下输出保持原样；
- 普通（未后台化）命令输出与既有事件契约不变；
- 新增测试覆盖尾部回显、结构化字段、原样透传与降级。

## 跨仓说明

`grape git --no-wrap` 的 CLI 参数剥离属于 `grape-dev/grape-cli` 仓（CLI 当前把未知参数
原样交给 git）。本仓实现包装层识别 `--no-wrap` 并原样透传；CLI 侧剥离该 flag 后即闭环。