# Spec: Issue #4506 — engine-status 健康分读取批量 ImportError 的部署完成度自检与显式降级

> 来源：Issue #4506 Spec（issue agent 评论 id 204353283，评级 ready / P1）。
> 本文件为开发侧落地摘要，验收口径以 Issue Spec 为准。

## 目标
1. 部署切流前对关键模块做 import 探活，半部署状态（部署包缺文件）**不得**通过预检（fail-closed，退出码 1）。
2. engine-status 健康分读取失败从「仅 warning 日志 + 判空」升级为**结构化降级信号**：条目保留
   `health_score=None`，显式标记失败的 runtime 与原因，聚合输出降级字段，日志提到 error 级并含 runtime id。
3. 核对 2026-11-26T16:17:07Z 的发布/重启时间线，把已核对范围与缺口回填 Issue。

## 背景事实（obs 实证，2026-11-26T16:17:07Z）
- 24 条 `engine-status: health_score read failed runtime=<id>: No module named
  'src.domains.runtime.engine.health_scorer'`，全部落在一个 trace
  `5f5b7b898429d714cf880efab9ed75ab`、source=`master`（A/主控进程）、窗口
  16:17:07.511–.638Z（127 ms）。
- 24 条对应 **12 个不同 runtime**（17591/17596/17604/17612/17616/17649/17687/17692/17725/17788/17814/17816），
  每个出现两次 —— 即「一次请求 × 12 台引擎 × 2 条绑定」。
- 同一窗口按 `No module named` 检索只有该模块，后续全窗口检索 `health_scorer` 仅这 24 条（秒级自愈）。

## 范围
### In
- `scripts/deploy_preflight.py`：新增 `check_critical_imports(role)`，对 runtime 域关键模块
  （`src.domains.runtime.engine.health_scorer`、`src.domains.runtime.engine.health`、`src.domains.runtime.public`）做可解析性 + 真实 import +
  必需符号探活；失败即 `Check.ok=False` → 退出码 1。
- `scripts/deploy_mysql_gate.py`：mysql 部署入口复用同一探活（阶段 0，先于备份/迁移/切流）。
- `src/domains/mgmt/routes/scenes.py`：`_engine_health_entry` 区分「健康行查询失败」与「健康分读取失败」，
  新增 `health_degraded` / `health_error` 标记；`_scene_engine_status` 聚合 `degraded_nodes` /
  `health_unavailable`，失败节点不落入 `offline_nodes` / `low_score_nodes`。
- 新增 `tests/deploy/test_issue_4506_critical_imports.py`、
  `tests/api/test_issue_4506_engine_status_degrade.py`。
- `docs/issue-4506/root-cause.md`：时间线核对结论（已核对范围 + 缺口）。

### Out
- 不改 `health_scorer` 打分算法与阈值。
- 不做全量模块 import 扫描（只覆盖 runtime 域关键模块）。
- 不新增外部监控系统；不改四进程部署目录布局。

## 技术方案
1. 探活采用 `importlib.invalidate_caches()` + `find_spec`（可解析性，避免直接执行重量级模块）+ 真实
   `import_module`（捕获传递依赖缺失/语法错误）+ 必需符号 `hasattr` 校验；任何异常都折算为 FAIL 并带出模块名。
2. 探活按角色给出清单：`mgmt`/`runtime` 两域都需 `health_scorer` + `engine.health` + `runtime.public`
   （engine-status 与派发链路在请求期延迟 import 这三个模块；`runtime.public` 的
   `engine_health_ok`/`derive_runtime_health` 还会在函数体内懒加载 `engine.health`），
   `insight` 无关键模块（PASS 并标注 skip）。未登记的角色一律 FAIL（fail-closed），不静默 skip。
3. 角色别名复用部署事实（systemd `GRAPE_PROCESS_ROLE=server`、`grape@worker.service` 等）：
   `server/main → mgmt`、`event/worker → runtime`。
4. engine-status 降级：条目新增 `health_degraded`（bool）+ `health_error`（`ExcType: msg`）；聚合新增
   `degraded_nodes`、`health_unavailable`；错误日志固定带 `health_scorer` 前缀，保证 obs `q=health_scorer` 可检索。

## 关键决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 探活深度 | 仅 find_spec / find_spec + 真实 import | 三段式（find_spec → import_module → 必需符号 hasattr） | 半部署可能缺的是 health_scorer 的传递依赖，find_spec 看不出；文件在但导出被改/截断也需拦下；预检进程短命，import 副作用随进程结束 |
| 探活粒度 | 全部模块 / runtime 域关键模块 | 关键模块 | Spec Out 明确不做全量扫描 |
| 降级口径 | 失败当低分 / 单列 | 单列 `degraded_nodes`，不计 `low_score_nodes` | 健康数据缺失 ≠ 引擎低分，避免派发预检误判 |
| 日志级别 | warning / error | error | 批量静默降级曾让派发预检失明；error 才能被告警/obs 兜住 |

## 验收
- [ ] `health_scorer` 不可导入 → 预检 FAIL（退出码 1）且输出模块名；可导入 → PASS；现有检查不回归。
- [ ] mysql 入口复用同一探活，探活失败即 GATE FAIL。
- [ ] engine-status 健康读失败仍 200，条目/聚合带降级标记，`offline_nodes`/`low_score_nodes` 不误报。
- [ ] 失败日志 error 级且含 runtime id（固定 `health_scorer` 前缀）。
- [ ] 现有与新增测试全绿。
- [ ] 根因时间线结论回填 Issue（含已核对范围与缺口）。
