# Issue #6743 任务拆解（task）

1. 新模块 `engine_exit_evidence.py`：classify / artifact 写盘 / record（打点+空 stderr 告警+连续
   升级）/ 启动健康检查 + 版本缓存。【红测试先行】
2. observability：`grape_engine_exit_total` Counter + `record_engine_exit_metric` 转发函数。
3. executor 接线：健康检查 fail-fast；200 行 stdout 尾采缓冲；done 收口统一 `record_engine_exit`。
4. 测试：`tests/runtime/test_engine_exit_evidence.py`（模块单测 + fake 子进程集成）。
5. 自审查 → 提交（红/绿拆分）→ push → PR（base=dev-liufei）。
