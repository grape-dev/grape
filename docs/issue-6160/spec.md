# Issue #6160 — 托管被限流时提示「服务暂时不可用」，应改为「操作过于频繁」

> 基线分支：`arch-weekly-11-yaw` | 类型：bug / P2 | Spec 来源：Issue #6160 评论「[issue agent] 📋 Spec Document」

## Objective

上游「协作者权限」接口对单账号限流 50 次/分钟，命中后返回 429 + `Retry-After`。
托管链路把 429 折叠成 502「托管服务暂时不可用，请稍后重试」，用户误以为平台宕机，
既不知道要等多久，也不知道是操作频率问题。

本改动把 429 独立分档为可恢复的频率限制：文案「操作过于频繁，请 1 分钟后重试」
（等待时长优先取上游 `Retry-After`，缺失兜底 60s），真 5xx 文案不变，
托管 / 修复托管 / 创建并托管三入口共用同一映射与话术。

## Scope

### In Scope

- 429（上游限流）识别与独立分档：HTTP 429 + `error_code=RATE_LIMITED` + `retryable=true`。
- 等待时长：优先上游响应头 `Retry-After`（含错误文本内嵌形态），缺失兜底 60s；本地不设默认
  钳制边界（按上游原值执行），需要收窄时由 `GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS` 显式
  配置，非法/矛盾值告警并退回「不钳制」。
- 落库 `host_error` 的分钟数与响应体同源（取自本次上游异常）；拿不到异常时只写不带
  分钟数的通用频率文案（避免 import 期冻结的「请 1 分钟」与 429 响应体分叉）。
- 三入口统一：`host_repo`（托管）、`repair_host`（修复托管）、`create_new_repo(host_after_create)`（创建并托管）。
- 前端托管入口按 `RATE_LIMITED` 渲染同一频率文案；中英词条同步。
- 单测覆盖 429 / 5xx 不变 / 敏感信息不外泄 / 三入口一致。

### Out of Scope

- 不改重试逻辑、退避策略与托管流程本身。
- 不改 404 / 401 / 403 / 5xx 既有分档语义。
- 不新增对外接口，不调整上游限流阈值。
- 不改变成功响应契约；失败响应在既有 `detail` 上**新增** `retryable` / `retry_after`
  两个字段，且托管、修复托管的限流分支由 503 改为 **429**（`error_code=RATE_LIMITED`）。
  依赖 503 判定的非 Web 调用方需按 `error_code` 分支处理，发布说明须标注这一状态码变化。

## Technical Approach

现状核对结论：`arch-weekly-11-yaw` **未包含** PR #3110（commit `a8aac25fec`，仅在
`feat/issue-6142` 分支）的 429 归因；该提交只覆盖托管入口预检，且文案为
「代码托管平台限流，请稍后重试」，不满足本 Issue 的文案与三入口统一要求。
因此在本 Issue 内一并落地 429 归因与用户可见文案。

实现路径：

1. `src/domains/mgmt/routes/_vcs_error_map.py`
   - `upstream_retry_after(err_or_data, default=60)`：响应头（键名大小写不敏感）→
     错误文本内嵌 `Retry-After` → 兜底 60s；非数字/非正值回落兜底；未配置本地边界则按上游原值。
   - `rate_limited_message(retry_after)`：唯一频率文案生成点，分钟数向上取整且至少 1 分钟
     （60s →「操作过于频繁，请 1 分钟后重试」）。
   - `host_rate_limited_detail(stage, ..., retry_after, step)`：429 结构化 detail
     （`RATE_LIMITED` / `retryable=true` / `retry_after` / 结构化阶段），不含上游原文。
2. `src/domains/mgmt/routes/repos.py`
   - `_v5_host_precheck` 的 `except RuntimeError` 统一用 `_classify_host_error` 分类；
     429 → 429 + Retry-After 响应头 + 诊断落 `rate_limited`（不再落 `upstream_unavailable`/502）。
   - `_host_failure_exception` 增加 `rate_limited` 分支（GitHub 分支与通用外层兜底共用）。
   - `repair_host` 的两处 `_RateLimitedError` 出口、webhook 查询/创建失败出口统一用同一文案。
   - `create_new_repo(host_after_create)` 失败出口按同一文案渲染 `host_error`，不回退 502 文案。
3. 前端 `src/api/frontend/app/src/views/ReposView.vue` 按 `error_code=RATE_LIMITED` 渲染
   `repos.host.rate_limited`；`shell/locales/{zh,en}/repos.json` 同步词条。
   展示层只对后端下发的 `detail.retry_after` 做「秒 → 分钟向上取整」，不持有兜底秒值——
   取整留在前端是为了让英文界面用英文词条（后端 message 只有中文），这属于显式展示规则，
   不是第二份等待时长口径；后端 `rate_limited_message()` 仍是唯一的文案与钳制来源。

## Key Decisions

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 429 识别口径 | 仅 status==429 / 兼容业务限流码 | status==429（`_classify_host_error` 单一分类源） | 避免把真 5xx 误判为限流 |
| 文案承载位置 | 服务端直出 / 前端词条映射 | 服务端唯一生成函数 + 前端词条同文 | 三入口一致，前端可多语言 |
| 等待时长 | 固定 1 分钟 / 读 Retry-After | 优先 Retry-After，缺失兜底 1 分钟 | 更准确且不改变交互 |
| 秒→分钟换算 | 截断 / 向上取整 | 向上取整、至少 1 分钟 | 提示不早于上游恢复时间 |

## Affected Modules

| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `_vcs_error_map.py` | 修改 | Retry-After 解析、频率文案、429 detail 映射 |
| `repos.py` | 修改 | 三入口复用统一映射，消除 502 折叠与 503 文案分叉 |
| `ReposView.vue` + `repos.json`（zh/en） | 修改 | 托管入口限流提示 |
| `tests/mgmt/test_issue_6160_rate_limit_copy.py` | 新增 | 429 / 5xx / 不外泄 / 三入口一致 |
| `tests/mgmt/test_issue_2126_host_diagnostics.py` | 修改 | 更新已变更的 `rate_limited` 文案断言 |

## Acceptance Criteria

- [x] 托管、修复托管、创建并托管命中 429 时返回/展示「操作过于频繁，请 1 分钟后重试」，不出现「服务暂时不可用」。
- [x] `Retry-After` 存在时按该值换算分钟（向上取整），缺失或非法时用 1 分钟。
- [ ] 真正的上游 5xx 仍返回 502「托管服务暂时不可用，请稍后重试」。
- [ ] 文案与响应体不含账号名、令牌、上游原始报文、内部地址。
- [ ] 三入口话术一致（同一文案生成函数）。
- [ ] 新增单测覆盖 429 / 5xx 不变 / 信息不外泄 / 三入口一致；现有测试全通过。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 上游以非 429 形态限流 | Med | 同时识别响应头/文本内嵌 `Retry-After`，日志留痕 |
| 误把 5xx 归为限流 | High | 仅 status==429 命中，加反向用例锁定 502 文案 |
| 文案变更触发既有断言失败 | Low | 同步更新 `test_issue_2126_host_diagnostics.py` 的文案断言 |