# Issue #7247 Spec：a2a handoff 派发失败回显 event_seq 与 failure_info

## 目标
`a2a handoff` 在事件已创建、派发阶段抛异常时，响应保留本次事件的 seq 与已落库的
`events.failure_info`，让调用方区分「未派发」与「已派发但失败」，不再按 seq=0 重复交办。

## 范围
- 服务端响应构造：派发失败分支输出 `event_seq`、`failure_info`、`suggested_command`、
  `dispatch_outcome`，`event` 与事件库真实终态一致。
- 两态：`dispatched_failed`（事件存在，带 `event_seq`）/ `not_dispatched`（无事件）。
- 重派入口复用已落库的 `suggested_command`（`POST /api/events/<seq>/redispatch`）。

## 非范围
- `run_a2a_dispatch()` 不接受 `queue_explicit` 的 TypeError（#7245/#7235）。
- CLI 输出格式与 `--json-out` 落盘实现（#7236 转 grape-cli）。

## 验收
- 派发异常响应含 `event_seq` 与 `failure_info` 六字段（error_type / error_code /
  retryable / manual_redispatch_required / failed_node / suggested_command）。
- `dispatch_outcome` 可判读两态，`not_dispatched` 不带 `event_seq`。
- `suggested_command` 可直接执行重派。
