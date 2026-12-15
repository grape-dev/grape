# Task: Issue #6922

- [x] `authz_pep` 抽出模块级 enforce 判定（`module_enforced`）。
- [x] `authz_global.build_registry` 展开延迟 include 路由。
- [x] 白名单 `configs/authz-shadow-allowlist.json` + 加载降级。
- [x] install 启动摘要：per-module enforce/shadow + 理由/复核日期。
- [x] 全局中间件按模块档位判定；enforce 403、shadow 落 decision_log。
- [x] 统一清单脚本 `scripts/authz_enforce_coverage.py`，能力门禁 + 白名单齐备性，退出码 0/1。
- [x] 回归测试 `tests/authz/test_authz_enforce_coverage.py`。
- [x] `pytest tests/authz -q` 通过。
- [ ] 域规则自检 + 建 PR + A2A qa。