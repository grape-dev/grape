# Spec: Issue #6650 — hermes ACP 收尾 consume_pending_errors 缺失致 AttributeError 与 exit=-1

> 来源：Issue 评论中的 Issue Agent Spec（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
client 缺少 `consume_pending_errors` 时 hermes ACP 收尾跳过该辅助能力并留 warning，正文已执行完成的任务不再被判为 `exit_code=-1`。

## 现状（根因）
`stream_execute` 与 `_run_acp_session` 收尾都裸调用 `client.consume_pending_errors()`（#6128 引入）。方法定义在 `acp_client.py` 的 `_ACPSimpleClient` 上，与调用点同源；运行期报 `AttributeError` 说明进程实际加载的 `acp_client` 与 `hermes_acp` 版本不一致（worker 工作区/发布包未原子更新、进程跨版本半同步）。异常被收尾外层 `except Exception` 捕获后 `yield ("done", exit_code=-1, ...)`，结果/usage 一并兜底丢弃。

## 成功标准
- 缺失该方法时两条收尾路径都正常结束（`exit_code` 非 -1），warning 可观测（含 client 类型）。
- 方法存在时行为不变：`stopReason=error` 仍消费 pending 错误并写 `error_events`（不回归 #6128）。
- 回归用例在未修复基线上变红（复现同签名 `AttributeError`），修复后转绿。

## 范围
- In：`src/domains/runtime/agents/hermes_acp.py` 两处收尾调用收敛到存在性兜底辅助函数；`tests/runtime/test_issue_6650_*.py` 两条路径的回归用例。
- Out：worker 代码一致性自检与部署原子化（本单只做崩溃面兜底，自检/发布编排属平台运行期发布流程）；不改 ACP 错误载荷模型（#6128）。