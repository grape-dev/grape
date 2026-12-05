# Issue #5347 待决策数值（pending-values）

落地来源：平台第 7 轮架构报告 C-1（待决策清单从「已登记」口头声明落仓内文档）。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_PENDING_REDIRECT_CACHE_MAX = 1024`（`src/domains/runtime/issues_center.py`，
  `_PENDING_REDIRECT_CACHE_MAX` 定义处）：
  <undecided: 需要单进程待解析 pending/ 链接并发量与每条内存占用实测
  （当前每条 (key, (ts, url, ttl)) 量级 <256B，1024 条 ≈ 256KB 封顶）>。
  当前 1024 为临时工作值（2^10 常规档位，非 measured 值）。

## 代登记（归属其它 issue）

- `COMMENT_ATTACHMENT_PROXY_TTL = 600` 的「回执消费典型跨度 << 600s」子项
  （平台待决策清单第 3 条）：归属 **Issue #5316**（转存失败兜底代理短 TTL 签名，
  定义于 `src/domains/runtime/vcs/api_client.py`）。本仓无 docs/issue-5316 目录，
  暂登记于此：
  <undecided: 本地无引擎任务不出队、无法本地实测回执消费跨度，需生产 agent
  拉取回执时间日志后定案>。数值本身（600s）已由本项目实测定案
  （evidence-v2/numeric_measurements.md 实验 2），仅消费跨度子项待决策。
