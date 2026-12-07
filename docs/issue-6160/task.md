# Issue #6160 — 任务拆解（task）

| # | 任务 | 产物 | 状态 |
|---|------|------|------|
| 1 | 核对基线是否含 #6142 的 429 归因 | 结论写入 spec/plan：未含，本单内落地 | 已完成 |
| 2 | 统一限流映射单点 | `_vcs_error_map.py`：`upstream_retry_after` / `rate_limited_message` / `host_rate_limited_detail` | 已完成 |
| 3 | 三入口复用映射 | `repos.py`：预检 / `_host_failure_exception` / repair / after-create | 已完成 |
| 4 | 前端词条与分支 | `ReposView.vue` + `locales/{zh,en}/repos.json` | 已完成 |
| 5 | 单测 | `tests/mgmt/test_issue_6160_rate_limit_copy.py`；同步 `test_issue_2126_host_diagnostics.py` 文案断言 | 已完成 |
| 6 | 门禁 | pytest 相关用例 + `make lint` + `scripts/check-arch.py` | 已完成 |
| 7 | 交付 | 原子提交 → push → PR #3120 → Issue 评论 → A2A QA | 已完成 |
| 8 | 评审整改（第 1-2 轮双轨 + 架构守护） | 钳制单点 + env 旋钮、静态文案去伪造分钟、三入口字段对齐、openapi 返回码；待定值登记 `pending-values.md` | 已完成 |