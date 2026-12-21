# Issue #7013 需求文档：heredoc 正文里的 `&` 不再判为后台执行

权威 Spec 见 Issue #7013 的 Spec 评论（Issue Agent 发布，评级 ready）。本文件为编码侧
落点摘要，不重复变更原 Spec 范围。

## 目标

终端命令前置校验的「后台执行」判定，只在真实 shell 层文本上进行：heredoc 正文与引号
内文本里的字符（如 Python 集合交集 `a & b`）不构成后台执行，含 heredoc 的正常前台命令
可直接执行并返回 stdout。

## 现状与缺口

- 复现（用户反馈后台 41605，coding-cli 3.1.6，cli 0.3.4，Linux-aarch64）：`python -
  <<'EOF' … a & b … EOF` 被判「使用了 & 后台执行」而拒绝执行，需改写为
  `set.intersection` 才能继续，每次命中多消耗一轮重试。
- 缺陷层：命令解析层按整串文本判定 `&`，未区分 heredoc 正文/引号内文本与真实 shell 操作符。
- `command_paths.command_for_process_scan()` 不能承担该判定：它对解释器刻意保留 heredoc
  正文（供下游长驻进程关键字扫描，见 `_heredoc_should_mask()`），复用它仍会把体内 `&`
  当成后台执行。

## 范围

In Scope：

- 后台执行判定入口（`command_paths.is_background_command()`）使用独立掩码：先剥离 heredoc
  正文（`<<EOF` / `<<'EOF'` / `<<"EOF"` / `<<-EOF`，含未闭合尾部）与引号内文本（保留换行），
  再对真实 shell 层判定 `&` 作业 / `nohup` / `setsid`。
- 真实后台写法（行尾 `&`、`nohup`、`setsid`）识别保持既有行为。
- 命令解析层单元测试：三种 heredoc 写法、引号内 `&`、真实后台 `&`、`&&` 连接符、fd 复制
  与重定向形态。该复现用例进回归集。

Out of Scope：

- 不改变后台执行本身的调度语义（既有 `&` / `nohup` / `setsid` 的放行与后台化行为不变）。
- 不改业务 Agent 技能文案/提示词。
- 不改 `command_for_process_scan()` 的掩码范围（它服务长驻进程扫描，与操作符判定是两种口径）。

## 验收

- [x] `python - <<'EOF' … a & b … EOF` 判为非后台，命令可前台执行并返回 stdout；
- [x] 真实后台写法（`cmd &`、`nohup cmd &`、`setsid`）识别不回退；
- [x] 单测覆盖三种 heredoc、引号内 `&`、真实后台 `&`、`&&` 连接符；
- [x] 复现用例入回归集（`tests/runtime/test_issue_7013_heredoc_background.py`）；
- [x] 现有测试全通过（命令解析相关用例 + 全量 runtime 回归）。
