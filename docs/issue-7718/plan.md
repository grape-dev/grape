# Issue #7718 方案设计

## 读面聚合

`src/domains/runtime/issues_center.py` 新增 `issue_status_event_readout(repo_key, issue_number)`：

- 按 `(repo_key, issue_id IN ('#N','N'))` 查询 events 表，排除系统留痕事件类型；
- 取最新在途事件 `inflight_event`、最近失败事件 `last_failed_event`、最新事件；
- 主状态驱动事件取在途优先、否则最新事件，输出 `current_event`、`current_event_seq`；
- 返回本次读数时点 `as_of`；查询异常降级为空读数。

`src/domains/runtime/routes/issues.py`：

- `_issue_status_payload` 显式增加上述字段（保持唯一出口形状）；
- `get_issue_status` 用聚合结果覆写主状态（在途存在且 issue 非 `completed`/`cancelled`），
  并透传事件读数与 `as_of`；缺台账回退路径补充 `as_of`。

## 测试

`tests/runtime/test_issue_7718_issue_status_inflight.py`：

- 历史 failed + 当前 running 组合断言主状态、inflight/last_failed/current_event_seq/as_of；
- 重派刷新：running→failed→新 running 后读数连续刷新；
- 无在途派发时 failed 与 last_failed_event 保持可用。
