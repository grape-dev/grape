# Plan: Issue #4506 — 部署预检 import 探活 + engine-status 显式降级

## 1. 事实链（为什么是这两处改动）
1. `src/domains/mgmt/routes/scenes.py::_engine_health_entry` 在请求路径内**延迟 import**
   `src.domains.runtime.public.get_health_score`（进而 import `src.domains.runtime.engine.health_scorer`）。
2. 该延迟 import 读的是**磁盘上的部署目录**；进程启动时未预加载该模块，所以部署包瞬时缺文件时请求期才炸。
3. 旧实现把异常压成 `log.warning` 并把聚合判据留在「未查询到健康档 → 不算低分」，于是 24 条日志之后
   响应里没有任何降级标记，派发前预检「看不见」这次数据缺失。
4. 因此两层修复缺一不可：**上线前拦住半部署**（预检 fail-closed）+ **上线后失败可见**（结构化降级 + error 日志）。

## 2. 变更设计

### 2.1 `scripts/deploy_preflight.py`
- 新增 `CriticalImport(module, symbols)` 数据类与 `CRITICAL_IMPORTS` 角色清单：
  - `mgmt`: `src.domains.runtime.engine.health_scorer`（`get_health_score`/`get_health_scores`）、
    `src.domains.runtime.engine.health`（`engine_health_ok`/`derive_runtime_health`/`parse_dt`）、
    `src.domains.runtime.public`（`get_health_score`/`engine_health_ok`/`derive_runtime_health`）
  - `runtime`: 同上（派发链路 `is_healthy`/`filter_healthy` 也在此模块）
  - `insight`: 空清单 → PASS + `skip:` 说明
- `_domain_of_role(role)`：`server/main→mgmt`、`event/worker→runtime`、其余按原值（复用 db_registry 的事实口径）。
- 未登记的角色 → FAIL（fail-closed），mysql 入口 `--role` 拼错/未来新角色不会静默跳过探活。
- `_import_probe(target)`：`invalidate_caches()` → `find_spec`（不可解析 = 缺文件）→ `import_module`
  （传递依赖/语法错误）→ 必需符号 `hasattr`；每步异常折算 `(False, detail)`。
- `check_critical_imports(role, probe=None)`：聚合成单个 `Check("critical_imports")`，失败带 hint
  「部署包不完整（半部署状态）…不要切流」。
- `run()` 在检查列表**最前段**（DB 检查之前）追加该项，保证 DB 不可用时也先暴露半部署。
- `run()`/`main()` 入口先统一归一化角色（`_domain_of_role`），让 `check_role`、
  `owned_tables_exist` 与探活看到同一个域——systemd 的 `server/event/worker` 端到端可用。

### 2.2 `scripts/deploy_mysql_gate.py`
- 新增 `phase_import_probe(role=None)`：懒加载同目录 `deploy_preflight`（`sys.path` 兜底），调用
  `check_critical_imports`，失败即 `GateError`（`GATE FAIL`，退出码 1）。
- CLI 新增 `--role`（默认 `GRAPE_PROCESS_ROLE` 或 `mgmt`），`main()` 在 **备份之前**执行阶段 0 探活。

### 2.3 `src/domains/mgmt/routes/scenes.py`
- `_engine_health_entry`：
  - 新增 `health_degraded: bool` / `health_error: str`（`ExcType: msg`）。
  - 健康行查询失败、健康分读取失败都记 `log.error`（含 runtime id）；健康分读取失败的消息固定前缀
    `engine-status: health_scorer health_score read failed runtime=`。
  - 健康分读取失败时 `health_reason` 若为空则补 `health_unavailable`，可读 `reason` 保持原语义。
- `_scene_engine_status`：
  - 新增 `degraded_nodes`（含健康行查询失败或健康分读取失败引擎的节点）与 `health_unavailable`（bool）。
  - 降级节点**不进入** `offline_nodes`/`low_score_nodes`：既有「unknown 不计 offline」判据保留，
    降级引擎 `health_abnormal=False` 故不会误判低分；显式单列避免消费方把「数据缺失」当「引擎异常」。
- 路由降级响应（配置读取/计算异常）补齐 `degraded_nodes`/`health_unavailable` 空值，保持响应字段一致。

### 2.4 测试
- `tests/deploy/test_issue_4506_critical_imports.py`
  - 真实仓库口径：`check_critical_imports("mgmt")` PASS（可导入）。
  - 探活失败注入（probe 抛 ImportError 语义）→ FAIL 且 detail 含模块名。
  - 真·缺模块（不存在的模块名）→ FAIL「不可解析」。
  - `main()` 退出码：探活失败 → 1（输出含模块名）；健康库 + 探活 PASS → 0（现有检查不回归）。
  - mysql 入口：`phase_import_probe` 复用同一实现，失败抛 `GateError`；`main(--dry-run)` 先跑探活。
- `tests/api/test_issue_4506_engine_status_degrade.py`
  - 健康分读取抛 ImportError → 路由 200，条目 `health_score=None`、`health_degraded=True`、`health_error` 非空。
  - 聚合 `degraded_nodes` 含节点、`health_unavailable=True`、`offline_nodes`/`low_score_nodes` 为空。
  - `log.error` 被调用且消息含 runtime id 与 `health_scorer`。
  - 混合节点（一台健康 + 一台降级）不误报 low_score。

## 3. 影响面
| 文件 | 类型 | 影响 |
|------|------|------|
| `scripts/deploy_preflight.py` | 修改 | 新增检查项（默认 PASS），失败即 exit 1 |
| `scripts/deploy_mysql_gate.py` | 修改 | 阶段 0 探活；失败即 GATE FAIL |
| `src/domains/mgmt/routes/scenes.py` | 修改 | 响应只新增字段，旧字段语义不变 |
| `tests/deploy/`、`tests/api/` | 新增 | 覆盖失败路径 |

消费方兼容：`engines[]` 仅新增键；`offline_nodes`/`low_score_nodes`/`all_offline` 语义不变。

## 4. 验证计划
- `python3 -m pytest tests/deploy/test_issue_4506_critical_imports.py tests/api/test_issue_4506_engine_status_degrade.py -q`
- 回归：`tests/api/test_deploy_preflight.py`、`tests/test_deploy_preflight_upstream.py`、
  `tests/api/test_issue_3508_scene_engine_health.py`、`tests/deploy/test_issue_4203_deploy_config.py`
- `make lint`（EXIT=0）；改动未触及 runtime engine/pipeline，按 AGENTS.md 无需跑 workspace 顺序用例。
