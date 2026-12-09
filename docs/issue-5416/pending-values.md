# Issue #5416 待决策数值（pending-values）

落地来源：MR !3290 架构守护第 1 轮 B2 数值占位条件项（复盘素材聚合截断
上限）。登记规则同 docs/issue-5490/pending-values.md：每条记录取值位置
（文件:行）、当前临时工作值、定案所需证据；定案后本节保留定案记录，代码
注释同步更新。

## 待决策数值

- `_CLIP_BODY_LIMIT = 20000`（`src/domains/runtime/review_materials.py`，
  `_clip()` 默认上限，env `GRAPE_REVIEW_CLIP_BODY`）：
  <undecided: 需要评论/事件 detail 正文字节数分布（p95）实测来收敛
  （超限静默截断，影响素材召回面）>。当前 20000 为临时工程占位。
- `_CLIP_TITLE_LIMIT = 500`（同上定义处，env `GRAPE_REVIEW_CLIP_TITLE`）：
  <undecided: 需要标题长度分布（p95）实测>。当前 500 为临时工程占位。
- `_CLIP_SUMMARY_LIMIT = 2000`（同上定义处，env `GRAPE_REVIEW_CLIP_SUMMARY`）：
  <undecided: 需要摘要字段长度分布（p95）实测>。当前 2000 为临时工程占位。
- `_CLIP_DETAIL_SUMMARY_LIMIT = 4000`（同上定义处，env
  `GRAPE_REVIEW_CLIP_DETAIL_SUMMARY`）：
  <undecided: 需要事件 detail 摘要长度分布实测>。当前 4000 为临时工程占位。
- `_CLIP_DETAIL_TITLE_LIMIT = 1000`（同上定义处，env
  `GRAPE_REVIEW_CLIP_DETAIL_TITLE`）：
  <undecided: 需要事件 detail 标题长度分布实测>。当前 1000 为临时工程占位。

## 代登记（归属其它 issue / PR 面）

- SSE 心跳/超时三值（`src/domains/runtime/routes/events.py`，归属
  Issue #5429 会话串行队列，env `CONVERSATION_*`）：
  - `_CONV_HEARTBEAT_INTERVAL_SEC = 12`
    <undecided: 需要代理/网关空闲断连窗口实测（心跳须小于该窗口并留余量）>。
  - `_CONV_STREAM_TIMEOUT_SEC = 300`
    <undecided: 需要会话流式总时长分布（p95）实测>。
  - `_CONV_DB_RUNNING_STALE_SEC = 600`
    <undecided: 需要「DB 生成中→流端真实产出」空窗分布（p99）实测>。
- `SCROLL_BOTTOM_TOLERANCE = 32`
  （`src/api/frontend/app/src/views/ChatView.vue`，归属 Issue #5445 滚动跟随；
  编译期前端常量，env override 不适用）：
  <undecided: 需要目标浏览器亚像素/异步高度漂移实测来收紧底部判定容差>。
- `programmatic-scroll settle window = 1000`
  （同上 ChatView.vue `scrollToBottom()`，归属 Issue #5445；
  编译期前端常量，env override 不适用）：
  <undecided: 需要目标浏览器平滑滚动收敛时长实测>。
- `_SUMMARY_MAX = 120` / `_LOG_TEXT_MAX = 8000`
  （`src/domains/runtime/agents/failure_phrasing.py`，归属 Issue #5454
  失败表述，env `GRAPE_FAILURE_SUMMARY_MAX` / `GRAPE_FAILURE_LOG_TEXT_MAX`）：
  <undecided: 需要失败事件摘要长度分布（p95）与失败日志尾部长度/卡片渲染
  成本分布实测>。当前 120/8000 为临时工程占位。
