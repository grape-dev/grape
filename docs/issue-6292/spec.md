# Issue #6292 — master-005 上游 502/503 风暴加固（需求文档）

## 背景
`ecs-grape-master-005-0001/0002` 业务 API 上游 `127.0.0.1:38081`（mgmt）整小时间歇
不可达，1h 网关错误 669 条（502×328、503×225、500×141）。四份 nginx 模板只有
`grape_worker` 声明了 `max_fails=2 fail_timeout=10s`，mgmt/event/insight 上游没有被动
健康检查，上游整段不可用时 nginx 永不放逐 peer，502 持续外泄。

## 目标（验收）
- 四份 nginx 模板的非 worker 上游（mgmt/server、event、insight）每个 peer 带
  `max_fails=2 fail_timeout=10s`，保留 #3847 的 ≥2 peer + 重试 + keepalive/Connection 约束。
- 同址双 peer 的失败计数摊派行为有文档，并有真实 nginx 摘流行为用例。
- `/faro/collect` 上游不可用（连接失败或上游 5xx）时降级 204，不放大成网关 5xx。
- auth send-code 失败可区分：provider 未配置（503 `EMAIL_NOT_CONFIGURED`）vs
  上游邮件不可用（503 `CODE_SEND_FAILED`）vs 落库失败（503 `CODE_STORE_FAILED`）
  vs 限流（429），并带结构化日志 `reason`。
- 500 三类端点（sandbox-templates / llm-credentials(/repo) / plugins/install）在 DB 写锁
  竞争时以 503 + Retry-After + `reason=db_busy` 外泄，不再是不透明 500；真正代码异常仍 500
  且日志带堆栈。

## 范围外
- 不改 #6256 的 db_lock 告警规则。
- 主机侧 38081 进程/重启计数/端口监听/db_lock 采样证据由 SRE 提供，作为验收证据回填。
- 不改前端页面/数据库结构/发布流程。

## 证据缺口
master-005-0001/0002 的应用/nginx 错误日志（5xx 异常栈原文）需 SRE 侧回填，用于把
DB 繁忙分类之外的真实代码缺陷收敛为单点修复；本实现先补齐可分类的 503 与完整堆栈日志。