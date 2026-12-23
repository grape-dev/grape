# Issue #6741 待决策数值（pending-values）

落地来源：PR #3727 复审（`_mask_session_id` 的披露阈值与保留段无来源声明）。
登记规则：每条记录取值位置（文件:行）、当前占位形态、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_SESSION_ID_MASK_HEAD` / `_SESSION_ID_MASK_TAIL`（`_mask_session_id` 的披露预算，
  取值位置：`src/domains/runtime/agents/failure_info.py` 与沙箱 wrapper
  `src/domains/runtime/agents/sandbox/wrappers/acp_wrapper.py` 的内联副本）：
  <undecided: 需要 hermes/openGW 真实 sessionId 长度分布 + 值班跨日志对账所需最短
  可辨前缀的实测（前缀过短定位不到会话，过长即回显）>。
  代码取 `<undecided>` 占位，未定期间整串隐藏（不下发任何可辨位）；
  定案时把实测对写进上述两处，`tests/runtime/test_issue_6741_constant_parity.py`
  强制两份副本同值。
  已定的是口径本身，不需要再测：可见位数不随 id 长度增长；隐藏段不短于可见段；
  留不出等长中间段的短 id 整串隐藏。