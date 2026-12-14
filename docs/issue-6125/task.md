# Issue #6125 — 任务拆解与落地清单

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 台账表迁移（DDL + post_check + 版本登记 + 表归属） | `src/domains/mgmt/migrations/user_attribution_pending.py`、`src/api/db_setup.py`（`202612140001`）、`configs/table_ownership.json` | ✅ |
| 2 | 台账读写实现（UPSERT / 认领 / 回填 / 可见面） | `src/domains/mgmt/user/attribution_pending.py` | ✅ |
| 3 | 台账 SQL 登记 + public 三函数导出 | `src/domains/mgmt/public/__init__.py`（`_ANY_QUERIES` + 5 个 public 原语） | ✅ |
| 4 | 历史归属回填原语（runtime public） | `src/domains/runtime/public/__init__.py::backfill_issue_user_id_by_login` | ✅ |
| 5 | 归因链重排（读移出 db_lock + 正/负缓存 + bot actor + 台账） | `src/domains/runtime/issues_center.py::_get_user_id_by_gitcode` | ✅ |
| 6 | 指标模块（install + no-op record） | `src/kernel/user_attribution_metrics.py` | ✅ |
| 7 | insight 启动注册 | `src/domains/insight/observability/__init__.py` | ✅ |
| 8 | 两条告警 | `deploy/alerts.yml`（`GrapeUserAttributionMissRatioHigh` / `GrapeUserAttributionMissBurst`） | ✅ |
| 9 | 路由白名单登记（防漂移守卫） | `src/kernel/gsb/route_config.py::PUBLIC_PRIMITIVES` | ✅ |
| 10 | 测试（12 + 4 例） | `tests/runtime/test_issue_6125_user_attribution.py`、`tests/deploy/test_issue_6125_attribution_alerts.py` | ✅ |
| 11 | 缓存隔离（进程内缓存跨用例污染） | `tests/conftest.py::_reset_user_attribution_cache` | ✅ |

## 验证口径

```bash
# 新增用例
python3 -m pytest tests/runtime/test_issue_6125_user_attribution.py \
                  tests/deploy/test_issue_6125_attribution_alerts.py -q
# 门禁
python3 scripts/check-arch.py            # RESULT: PASS
python3 scripts/check_db_lock_external_io.py   # 0 处命中
```

回归对照：基线 `arch-weekly-11-ljt` 上 `tests/mgmt`、`tests/runtime` 的既有失败集合与
本分支逐条一致（无新增红）；基线自带红项（`test_public_primitives_registry_sync` 的存量
漂移、`202611260016/017` 撞号、`test_d33_*` 的 id 类型/索引断言）与本单无关。