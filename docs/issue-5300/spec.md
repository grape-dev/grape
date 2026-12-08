# Issue #5300 需求文档：后台化命令输出落盘时序修复

权威需求见 Issue #5300 的 Spec 评论（Issue Agent 发布，评级 ready）。本文件为编码侧
落点摘要，不重复变更原 Spec 范围。

## 目标

- 后台化（超 30s 阈值）长命令结束后，`exit.code` / `stdout.log` / `stderr.log`
  可读且非空，调用方能在任务完成时判读真实结果；
- 消除 `git push` 等幂等敏感命令「首次已成功 → 输出为空 → 盲目重试 → cannot lock ref
  误导性失败」链路；
- 提供后台化结果为空时的远端核对降级指引；
- 新增覆盖「长耗时命令后台化 + 输出落盘时序」的复现单测。

## 范围

In Scope：
- `hwcloud_acp.py` 长命令进程快照回读等待 `exit.code` 完成哨兵；
- `git push` 等重试有副作用命令结果未确认时的「勿盲目重试」提示与结构化标记；
- `resource_stack.py` 等待/回读接口与 `completed` 字段；
- 降级指引文档与复现单测。

Out of Scope：
- openagent-go 外部仓的落盘格式与等待阈值语义（不改外部二进制）；
- grape-cli 客户端（`grape git` 为同步透传，非根因）；
- branch-guard / 凭据类问题（#4963 等）。

## 验收

- [x] 后台化命令进程结束后可读到完整 `exit_code` / `stdout` / `stderr`；
- [x] 首次 push 已成功时的重试链路给出明确「勿盲目重试」提示（或结果未知标记）；
- [x] 输出在完成哨兵前不判定完成（`completed=False`），无「空读即完成」；
- [x] 新增 `tests/runtime/test_issue_5300_process_output_timing.py` 复现并断言时序；
- [x] 相关既有测试（#5054 等）保持通过。