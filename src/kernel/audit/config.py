"""审计层运行参数：集中登记默认值与 env 覆盖入口。

每一项按 B2 数值五源登记：项目已记录值（primary_source）/ 实测
（measured）/ 推导或未定（<undecided>，policy bound）/ env 覆盖。
"""
from __future__ import annotations

import os


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


# B2 数值五源（primary_source）：复用平台既有观测/流缓冲上限，避免新增无出处数值：
# - 请求侧 8192：src/domains/insight/observability/process_memory.py:29
#   `_STATUS_MAX_BYTES = 8192`（文件读取上限，防病态大输入占内存）。
# - 响应侧 16384：src/domains/runtime/engine/agent.py:364（流输出缓冲上限 16384）。
# 覆盖：GRAPE_AUDIT_REQUEST_CAPTURE_BYTES / GRAPE_AUDIT_RESPONSE_CAPTURE_BYTES。
REQUEST_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_REQUEST_CAPTURE_BYTES", 8192)
RESPONSE_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_RESPONSE_CAPTURE_BYTES", 16384)

# B2 数值五源（primary_source）：平台埋点队列批大小 200 已在
# docs/track-ingest-budget.md「队列与批量」登记（src/domains/insight/track/store.py:45）。
# 覆盖：GRAPE_AUDIT_RETENTION_BATCH_SIZE。
RETENTION_BATCH_SIZE = _env_int("GRAPE_AUDIT_RETENTION_BATCH_SIZE", 200)

# B2 数值五源（primary_source）：src/api/git_repo_api.py 的列表接口统一
# `Query(50, ge=1, le=100)`（默认 50、上限 100），审计列表沿用该分页契约。
# 覆盖：GRAPE_AUDIT_QUERY_MAX_LIMIT / GRAPE_AUDIT_QUERY_DEFAULT_LIMIT。
QUERY_MAX_LIMIT = _env_int("GRAPE_AUDIT_QUERY_MAX_LIMIT", 100)
QUERY_DEFAULT_LIMIT = _env_int("GRAPE_AUDIT_QUERY_DEFAULT_LIMIT", 50)

# B2 数值五源（primary_source）：src/domains/runtime/im/feishu_async.py:52
# `FEISHU_CARD_TEXT_CHARS = 6000`（正文按 6000 字符切块避免 30KB 请求溢出）。
# 覆盖：GRAPE_AUDIT_MASK_TEXT_MAX_CHARS。
MASK_TEXT_MAX_CHARS = _env_int("GRAPE_AUDIT_MASK_TEXT_MAX_CHARS", 6000)

# B2 数值五源（primary_source）：src/kernel/cross_write.py:23
# `MAX_ATTEMPTS = 5`（补偿重试上限，含退避窗口 rationale）。
# 覆盖：GRAPE_AUDIT_WRITE_RETRIES。
WRITE_RETRIES = _env_int("GRAPE_AUDIT_WRITE_RETRIES", 5)

# B2 数值五源（primary_source）：src/kernel/chat_queue_metrics.py:70
# `STALE_SCAN_INTERVAL_S = 60` 是平台既有后台扫描周期；审计队列独立配置同名值避免耦合。
# 覆盖：GRAPE_AUDIT_QUEUE_DRAIN_INTERVAL_SECONDS。
QUEUE_DRAIN_INTERVAL_SECONDS = _env_float("GRAPE_AUDIT_QUEUE_DRAIN_INTERVAL_SECONDS", 60.0)

# B2 数值五源（primary_source）：审计 URI 查询参数 detail 的独立上限，不跟随分页/飞书文案
# 上限联动；默认沿用平台既有 100（src/api/git_repo_api.py Query le=100）与 6000
# （src/domains/runtime/im/feishu_async.py:52）档位，控制单条审计 detail 体积。
# 覆盖：GRAPE_AUDIT_QUERY_VALUES_MAX_ITEMS / GRAPE_AUDIT_QUERY_VALUE_MAX_CHARS。
QUERY_VALUES_MAX_ITEMS = _env_int("GRAPE_AUDIT_QUERY_VALUES_MAX_ITEMS", 100)
QUERY_VALUE_MAX_CHARS = _env_int("GRAPE_AUDIT_QUERY_VALUE_MAX_CHARS", 6000)

# B2 数值五源（primary_source）：docs/track-ingest-budget.md「队列与批量」登记 200 批大小；
# 独立审计队列批量配置，避免与保留期清理批大小联动。
# 覆盖：GRAPE_AUDIT_QUEUE_BATCH_SIZE。
QUEUE_BATCH_SIZE = _env_int("GRAPE_AUDIT_QUEUE_BATCH_SIZE", 200)
