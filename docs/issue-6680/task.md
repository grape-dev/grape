# Issue #6680 — 任务拆解

- [x] T1 需求/方案/拆解文档（docs/issue-6680/）
- [ ] T2 失败测试先行：`tests/deploy/test_issue_6680_log_pipeline.py`
      （compose alloy 服务在场与挂载、compose 配置组件与标签映射、断流告警 8 组合与
      noDataState、README 自检命令在场、宿主机版非回归）
- [ ] T3 `deploy/alloy-config.compose.alloy`（discovery.docker + relabel + loki.source.docker + loki.write）
- [ ] T4 `deploy/docker-compose.yml` 新增 alloy 服务（socket/containers 只读挂载、GRAPE_ENV/GRAPE_JOB/GRAPE_LOKI_URL）
- [ ] T5 `deploy/grafana/alerts/alerts-grape-logstream.json`（8 组合 absent_over_time 并集，noDataState=OK）
- [ ] T6 `deploy/README.md` + `deploy/grafana/README.md` 补链路与自检/告警说明
- [ ] T7 全量测试 + 自审查 + pre-pr 检查
- [ ] T8 建 PR（base=dev-liufei）+ Issue 评论 + A2A QA
