# Issue #7973 — 方案设计

## 技术方案
- 统一替换为时区感知 UTC：`datetime.now(timezone.utc)`。
- 既有 naive 时间相减或 `.isoformat()` 字符串消费口径处使用 `datetime.now(timezone.utc).replace(tzinfo=None)` 保持 naive UTC 等价语义与输出格式。
- `devstage_client._build_auth_header` 使用 aware UTC 生成等长 `%Y%m%dT%H%M%SZ` 签名日期。
- 按文件补齐 `timezone` 导入（`handler_async.py`、`vod_handler_async.py`、`repos.py` 函数内导入、`settings.py` 模块顶层导入）。
- 基线已由 `#7463` 完成 `direct_executor.py` 与 `agent.py` 9 处替换；rebase 后保留基线实现，本 PR 只承载剩余 6 处联动调用点。

## 风险与缓解
- naive/aware 混用：本 PR 改动点均产生 naive UTC 字符串，与下游 `fromisoformat()`、字符串比较及 SQL 存储保持一致。
- 字符串格式变化：本 PR 改动点保持无偏移 UTC 字符串，下游日志/DB/前端消费不变。
- 导入遗漏：修改文件逐一运行相关单测与 `make lint` 验证。
