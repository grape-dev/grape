# Spec: Issue #6922 — 全量 enforce 覆盖与 shadow 清单（REQ-01）

> 基线 dev-ch@83e84e4；Spec 来源 Issue #6922 评论（Issue Agent，2026-12-15）。

## 目标

把 authz「哪些模块已 enforce、哪些仍是 shadow、哪些路由/能力码未映射」从隐式环境变量
状态变成可复现、可验收的清单，并在启动摘要与 enforce 前置门禁显式暴露缺口。
服务端 PEP 是唯一授权点；清单与摘要属只读观测面，不改变判定结果。

## 影响对象

- `src/api/authz_pep.py`：`module_of` / `module_enforced` / `mode_for`，模块级 enforce 判定复用。
- `src/api/authz_global.py`：`build_registry` 展开延迟 include 路由；`effective_mode` 在
  `GRAPE_AUTHZ_GLOBAL` 基线上允许 `GRAPE_AUTHZ_ENFORCE_MODULES` 提升模块；install 启动摘要。
- `configs/authz-shadow-allowlist.json`：shadow 白名单（module/reason/review_on ISO-8601）。
- `src/domains/authz/service.py`：`prune_decisions` 与 `GRAPE_AUTHZ_DECISION_RETENTION_DAYS`，
  判定流水按窗口回收。
- `src/api/server_tasks.py`：mgmt 进程内小时级留存回收循环。
- `scripts/authz_enforce_coverage.py`：统一清单脚本，退出码 0/1。
- `tests/authz/**`：路由展开、启动摘要、白名单降级、拒绝路径、shadow 落库回归。

## 开关职责

- `GRAPE_AUTHZ_GLOBAL`：全接口 PEP 中间件档位（off/shadow/enforce），决定
  `build_registry` 命中的路由是否判定与拦截。
- `GRAPE_AUTHZ_MODE`：BFF 显式守卫（`authz_pep.authorize`）档位，决定已有显式守卫的面
  （`/api/authz/*` 等）是否判定与拦截。
- `GRAPE_AUTHZ_ENFORCE_MODULES`：模块级提升，只在对应层档位为 shadow 时把命中模块升为
  enforce；该层为 off 时提升不生效，仍全放行。

清单把两层分列打印（ROUTE / GUARD）：合并成一列会把「守卫已拦」当成「全接口已拦」，
按清单删白名单会放掉实际仍未被拦的面。模块在提升列表里但对应层开关为 off 时清单 FAIL，
让「未启用」不能被读成「已拦截」。

## 不变量与拒绝路径

- U-AUTHZ-01：受保护路由可推导能力码且守卫能力码已登记；enforce 前置门禁发现未登记
  守卫能力码即 FAIL（退出码 1），阻止 UNKNOWN_CAPABILITY 进入 enforce。
- U-AUTHZ-02：服务端 PEP 是唯一授权点，前端隐藏不算授权。
- enforce 模块：有权限 200；无权限 403 `PERMISSION_DENIED`（含 capability/scope/reason）。
- shadow 模块：调用仍 200，`grape_t_auth_decision_log` 落 deny 记录，不静默放行，
  判定故障放行并记日志，不混成 403。
- 判定流水留存：全接口 shadow 下每次命中写一行；<undecided: 需要业务留存要求或流水增长率实测>，
  未配置 `GRAPE_AUTHZ_DECISION_RETENTION_DAYS` 时默认 0（不自动清理）；mgmt 进程小时级回收仅在显式配置窗口后生效。
  分区/归档方案待留存要求确定后落地；登记见 `docs/issue-4253/pending-values.md`。
- 白名单扁平映射的值不是映射时按理由兜底并 warning 降级；启动摘要异常只告警不阻塞装配。
- 单模块回退：从 `GRAPE_AUTHZ_ENFORCE_MODULES` 移除并重启即回 shadow。

## 迁移与回滚

不改表、无 DDL。白名单缺失或损坏按无白名单降级并 warning，不阻塞启动。
开 shadow 前的操作前提：回收循环已启动（日志 `Authz decision log retention loop started`），
留存窗口按观察期设定；影子期写入量 ≈ 命中请求量，行数上界由留存窗口决定。
回滚：删除新增脚本与白名单、还原 `src/api/authz_*` 与留存回收改动；单模块回退移出 enforce 列表重启。
切换 `GRAPE_AUTHZ_ENFORCE_MODULES` 前备份 `/etc/grape-authz/env`。

## 范围外

不新增能力码、不改 5 域 scope、不引入 deny/ABAC/ReBAC、不扩 REQ-02/03、不做严格阻断模式、不改前端。

## 验收

- AC-01 `python scripts/authz_enforce_coverage.py` 可复现，逐模块输出 ROUTE / GUARD 两列档位
  （E/S/- = enforce/shadow/off）与白名单理由/复核日期，退出码 0；模块在提升列表而对应层开关为
  off 时输出 `HALF_ON_ENFORCE` 并退出码 1。
- AC-02 未 enforce 模块出现在白名单，启动日志含理由与复核日期（ISO-8601）。
- AC-03 中间件用例覆盖：模块 enforce 下越权 403 `PERMISSION_DENIED`、shadow 下 200 且留
  deny 日志、PDP 不可用时 enforce 503 `AUTHZ_UNAVAILABLE`。
- AC-04 shadow 调用 200 且 decision_log 有对应 deny 记录；窗口外流水被回收、窗口内保留。
- AC-05 `authz_capability_coverage.py` RESULT: PASS、missing=0；enforce 前置门禁未知守卫能力码 0。
- AC-06 `pytest tests/authz -q` 全部通过。
