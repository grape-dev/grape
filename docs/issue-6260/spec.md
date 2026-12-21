# Issue #6260 需求文档：后台化命令结果可判读

权威需求见 Issue #6260 的 Spec 评论（Issue Agent 发布，评级 ready）。本文件为编码侧落点
摘要，不重复变更原 Spec 范围。

## 目标

- 长耗时命令（尤其 `grape git push`）因超时被后台化后，调用方一次回读即可判定
  「运行中 / 成功 / 失败 + 原因」，不再只拿到空 stdout/stderr 与空 exit.code；
- 后台进程仍在运行时给出明确「运行中」状态与进程标识/日志路径，杜绝把空结果误判为
  成功或失败，避免 Agent 旁路 `git fetch` + `pulls get` 与盲重试；
- 输出过大时回传可判读摘要（branch-guard 阻断原因 > 失败错误行 > 成功 refs 行）。

## 现状与缺口

Issue #5300（MR !2791，已合入 weekly-mys）补齐了「等待 exit.code 完成哨兵 + 输出 settle
后回读」的时序，但仍存在缺口（反馈 28452 / proc-1376510）：

- 回读结果只有 `exit_code` 与 `completed`，没有「运行中 / 成功 / 失败 / 未知」状态区分；
  长耗时 push 超过等待上限时退化为一句 `result unknown`，与真正的失败无法区分；
- `completed=True` 但输出为空时仍可能被当成成功读取，违反「空输出不得当成成功」；
- 大输出只回显尾部 N 行，branch-guard 阻断原因等关键行可能被淹没，没有摘要回传。

## 范围

In Scope：

- `resource_stack.py` 回读结果的 `status` 状态语义（running / success / failure / unknown）、
  空输出语义、超大输出摘要；
- `hwcloud_acp.py` 装饰层把状态写入结构化字段与工具结果文案，运行中给出进程标识与
  巡检指引；
- 帮助文档说明后台化后如何判读 push 结果；
- 新增/扩充覆盖「运行中 / 成功 / 失败 / 空输出 / 摘要」的用例。

Out of Scope：

- openagent-go 外部二进制的落盘格式与后台化阈值（不改外部二进制）；
- `grape git push` 凭据注入与 branch-guard 规则本身；
- 历史已结束后台任务的补数。

### 落盘边界（#5300 同边界）

后台化进程的 stdout/stderr/exit.code 由 openagent-go 负责写入；本仓只消费这三条路径，
无法替外部二进制落盘。因此本 PR 的职责是**读取语义**：把已落盘的数据判成
running/success/failure/unknown，并对「exit.code 未落盘 / 输出为空」给出准确口径，
而非在仓内新增重定向或落盘逻辑。若外部进程结束时始终不写 exit.code 与输出（反馈
28452 / proc-1376510 的形态）且 PID 已消失，本仓只能给出 `unknown` 并要求核对远端；
要彻底消除旁路 `git ls-remote` / `pulls get`，需 Issue 侧确认 openagent-go 落盘保证
（是否保证结束后必写 exit.code 与至少一条输出），属于外部二进制范围。

## 验收

- [x] 后台化命令在等待上限内结束且 exit.code 已落盘时，回读结果 `status` 为
      `success`（exit 0 且有输出）或 `failure`（非 0），并带可判读尾部/摘要；
- [x] 超过等待上限仍在运行时 `status=running`，带进程标识与日志路径，不误判成功；
- [x] `exit 0` 但 stdout/stderr 均为空时 `status=unknown`，绝不显示为成功；
- [x] 超大输出回传摘要，优先级 branch-guard 原因 > 失败错误行 > 成功 refs 行；
- [x] 帮助文档说明后台化后如何判读；现有测试全部通过，新增用例覆盖上述语义。