# Issue #6160 — 实现方案（plan）

基线：`arch-weekly-11-yaw`。目标：429 限流独立分档为「操作过于频繁，请 1 分钟后重试」，
三入口（托管 / 修复托管 / 创建并托管）共用同一映射与话术，真 5xx 不变，不泄露敏感信息。

## 现状核对

- `arch-weekly-11-yaw` 不含 PR #3110（`a8aac25fec`，仅 `feat/issue-6142`）：`_vcs_error_map.py`
  无 `RATE_LIMITED` 归因。
- 429 当前走向：
  1. `host_repo` → `_v5_host_precheck` 的 `except RuntimeError` 兜底 502（默认文案「托管服务暂时不可用」）；
  2. `host_repo` 外层/GitHub 分支 → `_host_failure_exception` 把 `rate_limited` 也折成 502；
  3. `repair_host` → `_RateLimitedError` 抛 503「GitCode API 调用过于频繁，请稍后重试」；
  4. `create_new_repo(host_after_create)` → 返回 `host_error=_host_error_text("rate_limited")`
     =「代码托管平台限流，请稍后重试」；
  5. 前端 `ReposView.vue` 对 `UPSTREAM_*` 统一渲染「托管服务暂时不可用（…），请稍后重试」。
- 结论：文案、状态码、三入口口径均分叉，需一并收敛。

## 改动方案

### 1) 错误映射单点（`_vcs_error_map.py`）

- `upstream_retry_after(err_or_data, default=60)`：优先级 = 响应头 → 文本内嵌 → 兜底；
  非数字/≤0 回落兜底；结果钳制 1–3600。
- `rate_limited_message(retry_after)`：唯一文案生成点，`ceil(seconds/60)` 且至少 1 分钟，
  60s →「操作过于频繁，请 1 分钟后重试」。
- `host_rate_limited_detail(stage, err_or_data=None, message="", retry_after=60,
  step="precheck_permission", host_status="partial", retry_hint="")`：429 detail，
  `error_code=RATE_LIMITED`、`retryable=true`、`retry_after`、`upstream={stage,status:429,retryable:true}`；
  不读上游原文入响应体。

### 2) 三入口统一（`repos.py`）

- `_v5_host_precheck`：`except RuntimeError` 用 `_classify_host_error(e)` 单一分类；
  429 → 429 HTTPException（带 `Retry-After` 响应头）+ `fail_record("precheck_permission","rate_limited","partial")`。
- `_host_failure_exception`：新增 `rate_limited` 分支 → 429 + 统一文案；其余保持 502 不变。
- `_host_error_text["rate_limited"]` 改为统一文案「操作过于频繁，请 1 分钟后重试」；
  新增 `_host_rate_limited_message(err)` 薄封装（动态分钟数）。
- `repair_host`：`_RateLimitedError` 两处出口 → 429 `RATE_LIMITED`（取代 503 分叉）；
  webhook 查询/创建失败若分类为 `rate_limited` → 返回 `retry_after` 与统一文案。
- `create_new_repo(host_after_create)`：记录 `_last_err`，限流失败时用统一文案（不追加
  「已重试 N 次」），响应体带 `retry_after`、`host_status=rate_limited`。

### 3) 前端（`ReposView.vue` + zh/en `repos.json`）

- `hostAndSelect` 增加 `RATE_LIMITED` 分支：按 `detail.retry_after`（缺失 60s）向上取整分钟，
  渲染 `repos.host.rate_limited`（「操作过于频繁，请 {{minutes}} 分钟后重试」）。
- en 同步 "Too many requests, please try again in {{minutes}} minute(s)"。
- 其余 `UPSTREAM_*` 分支维持 5xx 原文案，不动。

### 4) 测试

新增 `tests/mgmt/test_issue_6160_rate_limit_copy.py`：

1. `upstream_retry_after` 解析：响应头大小写/文本内嵌/缺省 60/非法回落/钳制/自定义 default。
2. `rate_limited_message`：60→1 分钟、120→2、30→1、3600→60。
3. `host_rate_limited_detail`：429 / `RATE_LIMITED` / `retryable=true` / 不含上游 URL/报文。
4. `_v5_host_precheck`（monkeypatch `with_oauth_token` 抛 429）：HTTP 429 + `Retry-After: 120`，
   detail 文案「操作过于频繁，请 2 分钟后重试」，诊断落 `rate_limited`。
5. 5xx 回归：`_v5_host_precheck` 抛 500 → 502 且文案「托管服务暂时不可用，请稍后重试」。
6. `_host_failure_exception("host_setup", 429 err, "rate_limited")` → 429 + 同一文案。
7. 三入口一致：`_host_failure_exception`（托管/GitHub）、`repair_host` 的
   `_RateLimitedError` 出口、`create_new_repo` 失败文案 三处均等于 `rate_limited_message(60)`；
   且均不含账号名 / token / 上游 URL。
8. 更新 `tests/mgmt/test_issue_2126_host_diagnostics.py` 的 `_host_error_text("rate_limited")` 断言。

## 风险与对策

| 风险 | 对策 |
|------|------|
| 上游非 429 形态限流 | 文本内嵌 `Retry-After` 也识别，日志留痕 |
| 5xx 被误判限流 | 仅 429 命中，反向用例锁 502 文案 |
| 既有断言受文案变更影响 | 机械检索并同步更新（#2126） |
| 前端旧分支拦截 | `RATE_LIMITED` 不落 `UPSTREAM_*` 前缀，独立分支优先匹配 |

## 验证

```bash
python3 -m pytest tests/mgmt/test_issue_6160_rate_limit_copy.py \
  tests/mgmt/test_issue_2126_host_diagnostics.py \
  tests/mgmt/test_issue_5464_rehost_after_unbind.py \
  tests/mgmt/test_issue_3354_host_after_create_retry.py -q
make lint
python3 scripts/check-arch.py
```