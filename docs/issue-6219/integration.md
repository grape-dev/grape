# Issue #6219 接入契约与消费方改动清单

## 结论：实体改动点在 vod 运行时仓库

`grep -rn "findRunningSceneTasks\|persistRun\|t_vod_task\|hdvodmngservice" src/`（本分支）
无任何命中。看门狗自动入库分支、Java persist 入口与 `t_vod_task` 结果表均在**任务编排
运行时（vod 服务）**内。本仓 `grape` 只提供共享组件，按 Issue #5217 同一模式交付：

1. `src/domains/runtime/engine/run_result_ingest.py`（兜底扫描 + 幂等判重的唯一实现）；
2. `src/kernel/auth_sdk/service_token.py` 的受限 `persist` scope 原语；
3. 本文档：vod 侧接入契约 + 改动清单 + 回归方式；
4. 两个回归测试文件。

不接下列改动，则生产 run 900300 类链仍不会自动入库、persist 入口仍 401，Spec 验收不闭环。

## 一、看门狗兜底入库（消费方改动点）

run 目录约定与 `run_stage_meta` 一致：`<runs_root>/<run_id>/<stage>/meta.json`，单段
`meta.status == "success"` 为段成。

在既有 `findRunningSceneTasks`（只扫台账表 RUNNING 场景行）**之外**新增兜底分支，
不改变其语义：

```python
from src.domains.runtime.engine.run_result_ingest import sweep_ingest

# STAGE_ORDER = 场景链五段阶段名（按运行时实际阶段目录给定）
stats = sweep_ingest(
    runs_root,                        # run 目录根
    STAGE_ORDER,                      # 五段阶段名
    result_exists=lambda rid: ...,    # 查结果表是否有该 run 行（见第三节）
    ingest=lambda rid: ...,           # 执行一次入库（persist）
)
# stats: {"scanned_ok", "candidates", "ingested", "skipped", "failed", "run_ids"}
```

命中条件 = **全部阶段 success 且结果表无该 run 行**；阶段未齐、已入库、run_id 不安全
（含路径分隔符/`..`）均跳过，单 run 失败不阻断整轮。

## 二、persist 入口受限鉴权（消费方改动点）

`persistRun` 首行 `requireAdmin` 是无登录态 worker 401 的根因。改动要求：**仅 persist
入口**增加受限 service token 分支，不全局放开 requireAdmin：

```python
from src.kernel.auth_sdk.service_token import (
    generate_persist_service_token, verify_persist_service_token,
)

# 无人值守 sre 生成（与平台共享 GRAPE_SERVICE_SECRET）
token = generate_persist_service_token("sre")
# 请求头携带 X-Service-Token: <token>

# persist 入口：登录管理员 OR 受限 persist token，二选一放行
if not (is_admin(user) or verify_persist_service_token(header_token)):
    raise Unauthorized("未登录或登录已过期")
```

Java 侧若自实现校验，令牌格式/签名必须一致：

- 无 scope 旧格式：`{source}.{target}.{timestamp}.{hmac_sha256}`（4 段）
- **persist 受限格式**：`{source}.{target}.persist.{timestamp}.{hmac_sha256}`（5 段）
- 签名载荷：`{source}.{target}.persist.{timestamp}`，密钥 `GRAPE_SERVICE_SECRET`，
  `HMAC-SHA256` 小写 hex；TTL 60s、时钟漂移容忍 ±5s、常量时间比较；
- 校验方必须以 `expected_scope=persist` 口径校验：**无 scope 的普通令牌一律拒绝**，
  避免把通用内部令牌复用成 persist 写权限。
- 反向约束（Issue #6219 QA 复审）：通用 `verify_service_token(token)`（无
  `expected_scope`）**一律拒绝带 scope 的令牌**，persist 令牌不得作通用 `/internal/*`
  凭据；非法 scope（如 `persist.admin`）生成/校验均显式失败，不降级为无 scope 通用令牌。

## 三、幂等判重（消费方/结果表改动点）

1. 入库前先查结果表：存在该 `run_id` 行 → 跳过（`sweep_ingest` 已内置首判 + 锁内二次判重；
   同一进程并发已串行化）。
2. **多副本/跨进程最终幂等由结果表保证**：结果表对 `run_id` 建唯一约束，或入库使用
   upsert（`INSERT ... ON CONFLICT(run_id) DO NOTHING`）。这是接入方职责，否则多副本同时
   扫描仍可能各写一次。

## 四、回归

本仓可直接执行：

```bash
python3 -m pytest tests/runtime/test_issue_6219_run_result_ingest.py \
                  tests/kernel/test_issue_6219_service_token_scope.py -q
python3 -m pytest tests/runtime/test_issue_5217_run_stage_meta.py \
                  tests/contracts/test_issue_699_phase5_contracts.py -q
```

覆盖：五段全成判定、候选筛选、已入库跳过、并发只入库一次、单 run 失败不抛、run_id
路径安全；受限 scope 通过/普通令牌拒绝/旧格式兼容/单机模式跳过。

vod 侧验收（run 900300 类链）：构造五段全成、结果表无该 run 行的 run 目录 → 看门狗
兜底分支一轮后结果表出现该 run 行且 run 目录结果不再滞留；再跑一轮 `candidates=0`；
无人值守 sre 携 persist scope 令牌调 persist 入口返回成功而非 401；无 scope 令牌仍 401。