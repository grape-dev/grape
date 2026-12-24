# Spec: Issue #6809 — db_lock 长持有 × 网关多上游 5xx 的检测 / 告警 / 建档闭环

权威 Spec 以 Issue #6809 评论（[issue agent] 📋 Spec Document）为准，本文件为开发侧落点摘要。

## 目标

把「全局 db_lock 长持有 + 网关多上游同时 5xx」从事后手工扫窗口变成自动闭环：

1. **时序采集**：db_lock 看门狗采样落 insight 窗口桶聚合（owner/held/depth/service/10min 桶），
   提供 `lock_hold_p95` / `lock_hold_p99` / `holds_over_threshold`（held ≥ 120s 计数）口径与查询。
2. **联合告警**：`网关 5xx > 1,000/10min` 且 `lock held ≥ 120s 采样 ≥ 3 次/10min` → 单条事故告警；
   去重键 = 10min 窗口桶 + 首个命中上游；告警体附已覆盖该事故的 issue 链接（事故台账）。
3. **6h 兜底扫描**：本小时无新告警族时回扫 6h，命中「峰值 > 1k/10min 且无事故记录」即建单，
   同事故不重复。
4. **自证统计**：每轮输出窗口 / 5xx 峰值桶 / 锁长持有次数 / 命中、新建、跳过。

## 边界

- 不修锁根因（#6256/#6724/#6711/#6717/#6735）、不做指纹库 #6767、不做 beta 502 专项 #6750。
- 采样不在持锁路径做外部 IO；insight 侧只写窗口桶聚合值（不落逐秒原始采样）。
- DDL 只在 insight 域，MySQL/SQLite 双后端分支，迁移走注册式新编号脚本。
