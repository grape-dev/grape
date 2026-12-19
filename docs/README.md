# Grape 文档导航 · Documentation

[项目首页](../README.zh.md) · [Project home](../README.md) · [Installation](../SETUP.HUMAN.md) · [Configuration](CONFIGURATION.md) · [Deployment](DEPLOYMENT.md)

## 安装与使用

| 想做什么 | 从这里开始 |
| --- | --- |
| 在本机运行 Grape | [安装与启动](../SETUP.HUMAN.zh.md) · [安装自检清单](0-to-1-checklist.md) |
| 第一次使用平台 | [快速上手](../help/usage/quickstart.md) · [常见问题](../help/usage/faq.md) |
| 配置平台和执行引擎 | [平台配置参考](CONFIGURATION.zh.md) · [执行引擎](../help/usage/runtimes.md) · [模型网关](deployment/model-gateway-alignment.md) |
| 排查环境变量 | [服务端](../help/usage/server-environment-variables.md) · [Agent](../help/usage/agent-environment-variables.md) |
| 部署与运维 | [上线部署](DEPLOYMENT.zh.md) · [监控](../help/usage/monitoring.md) · [Worker 重启可用性基线](deployment/worker-restart-slo.md) |

## 接口与开发

| 主题 | 参考文档 |
| --- | --- |
| API 与命令行 | [OpenAPI 认证与接口索引](openapi/README.md) · [CLI](../help/usage/cli.md) |
| 任务与仓库 | [任务接口](openapi/01-tasks.md) · [仓库接口](openapi/02-repos.md) · [任务日志](openapi/09-task-logs.md) |
| Agent 与技能 | [Agent 接口](openapi/03-agents.md) · [技能接口](openapi/05-skills.md) · [技能使用](../help/usage/skills.md) |
| 系统设计 | [沙箱](sandbox/README.md) · [锁获取顺序](lock-ordering.md) · [版本更新闸门](version-gate.md) |
| 参与贡献 | [贡献指南](../CONTRIBUTING.md) · [文档安全与敏感信息规范](DOCUMENTATION-GUIDE.md) |

## 查找历史设计与 Issue

**知道 Issue 编号**时，先打开 `docs/issue-<编号>/`。例如，排查 [#5371 的 Windows Worker 探活问题](issue-5371/)时，可按需要查看[问题与验收条件](issue-5371/spec.md)、[实现方案](issue-5371/plan.md)或[任务记录](issue-5371/task.md)。各目录收录的文件可能不同。

**只知道关键词**时，在仓库根目录运行以下命令。第一条查找标题，第二条搜索正文，适用于 PowerShell 和 Bash。

```sh
git grep -n -i -E '^#+ .*worker' -- docs
git grep -l -i -F 'issue #5371' -- docs
```

较早的需求和计划还可在 [issues/](issues/) 和 [plans/](plans/) 中查找。按迭代追溯可查看 `weekly-*`，按版本追溯可查看 `new-version*`。设计记录可能包含尚未实施的方案，核对当前行为时请结合对应版本的代码和测试。
