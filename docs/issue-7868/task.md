# Issue #7868 — 任务拆解

- [x] 核对在途 PR #4512 / #4523 / #4546（并记录 #4506）差异，确定不重复范围。
- [x] 大列全量聚合：列表事件轻量聚合（列裁剪 + 去 cascade/终端解析）。
- [x] 串行 SQL ×10+：repo key 探测并单查询；`_query_tasks` 去重复 issue 查询；`_issue_stage_map` 跳过冗余兜底。
- [x] 锁内读：`list_repo_issues` / `_issue_status_by_ids` / `_get_issue_title` / 附件 issue 行读取迁 `runtime_read`；收紧 read-path-lock 基线。
- [x] 全量逃生口与失效触发点：空编号零 SQL；处置/附件写清缓存；schema probe 并发单飞与失效。
- [x] 新增回归测试并执行相关测试与静态门禁。
- [ ] 部署后 faro 同口径 24h 复测（编码环境无生产监控访问，记录基线与方法待生产复测）。
