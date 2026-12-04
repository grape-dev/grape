# Task: Issue #4506 — 部署预检 import 探活 + engine-status 显式降级

> 拆分与勾选状态（完成后打勾）。每个任务一个原子提交。

## 1. 部署预检（切流前 fail-closed）
- [x] `scripts/deploy_preflight.py`：`CriticalImport` / `CRITICAL_IMPORTS`（mgmt、runtime 两域清单）
- [x] `_domain_of_role`（server/main→mgmt、event/worker→runtime，与 db_registry::ROLE_DOMAIN 口径一致）
- [x] `_import_probe`（`invalidate_caches` + `find_spec` + 真 import + 必需符号）
- [x] `check_critical_imports(role, probe=None)`，失败 `Check.ok=False` + hint（不要切流）
- [x] `run()` 把该项排在最前段（DB 检查之前）

## 2. mysql 入口复用
- [x] `scripts/deploy_mysql_gate.py::phase_import_probe`（懒加载同目录 deploy_preflight，失败 GateError）
- [x] CLI `--role`（默认 `GRAPE_PROCESS_ROLE` 或 mgmt）+ `main()` 阶段 0 先探活再备份
- [x] 模块 docstring 阶段表补 preflight

## 3. engine-status 显式降级
- [x] `_engine_health_entry`：新增 `health_degraded`/`health_error`；健康行查询失败与健康分读取失败均 error 级 + runtime id
- [x] 健康分读取失败日志固定前缀 `engine-status: health_scorer ...`（obs `q=health_scorer` 可检索）
- [x] `_scene_engine_status`：`degraded_nodes` / `health_unavailable`，降级节点不进 `offline_nodes` / `low_score_nodes`
- [x] 路由降级响应与「场景不存在」响应补齐新字段；route description 说明 #4506 语义

## 4. 测试
- [x] `tests/deploy/test_issue_4506_critical_imports.py`（24 用例：PASS/FAIL/缺文件/缺符号/角色别名/退出码/mysql 复用与执行顺序）
- [x] `tests/api/test_issue_4506_engine_status_degrade.py`（10 用例：条目降级/日志/聚合单列/混合节点/可达性派生失败/路由 200/dual-scope 会话令牌可读）

## 5. 根因核对
- [x] `docs/issue-4506/root-cause.md`：obs 证据（24 条 = 12 runtime × 2、单 trace、127ms）、四进程共用部署目录、发布记录缺口
- [ ] Issue 评论回填结论（含缺口与 sre 待补项）

## 6. 门禁
- [x] `python3 -m pytest tests/deploy/test_issue_4506_critical_imports.py tests/api/test_issue_4506_engine_status_degrade.py -q` → 34 passed
- [x] 回归：`tests/api/test_deploy_preflight.py` / `tests/test_deploy_preflight_upstream.py` / `tests/api/test_issue_3508_scene_engine_health.py` / `tests/deploy/test_issue_4203_deploy_config.py` → 59 passed
- [x] `make lint`
- [x] `python3 scripts/check-arch.py`（改动未触及 runtime engine/pipeline，按 AGENTS.md 仍跑一次）

## 7. 交付
- [x] docs/issue-4506/{spec,plan,task,root-cause}.md
- [x] commit + push `feat/issue-4506`
- [x] 创建 PR（base `weekly-13-zj`）+ Issue 评论
- [x] 以 `weekly-13-zj` 为新基线重构 head：6 个 #4506 提交逐条 cherry-pick，diff 收敛为 10 文件 +991/-7（剔除混入的 #4447/#4449/#4453/#4461/#4474/#4479 sandbox 流水线内容）
- [ ] A2A 通知 QA 重走三项门禁（架构守护/开源合规/回归）