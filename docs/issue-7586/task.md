# Task: Issue #7586 任务拆解

| # | 切片 | 内容 | 验收映射 |
|---|------|------|---------|
| 1 | 解析器收敛 | os_adapter 补路径 + probe 默认 find_cli + is_cli_missing_reason | 窄 PATH 探测 available（参数化单测，GUI 宿主排除） |
| 2 | 终态分类与窗口 | cli_missing 分类、终态窗口、限频通路、终态审计、脱敏定位字段、指标 Counter | 同 host+engine ≤1 条/h；circuit 不 300s 续期；审计一条；恢复 RECOVERED；无令牌明文 |
| 3 | installed 收敛 | engine_health_ok 远端 installed + shadow 指标；register/heartbeat 写入侧 apply_runtime_state 派生 offline | 两入口后 status=offline、不进候选池、列表 install_state=missing |
| 4 | 软归档 + 展示 + deploy | 僵尸软归档幂等；get_runtimes install_state；alerts.yml/grafana 分列 | 软归档二次调用无新审计行；面板可区分 |
| 5 | 回归 | 全量相关测试 + 现有 #3928/#6708 套件 | 全部通过 |
