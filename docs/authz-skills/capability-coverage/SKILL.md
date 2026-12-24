---
name: capability-coverage
description: 盘点 Grape 菜单→路由→auth 能力码，补齐遗漏并跑覆盖门禁。Use when adding a menu/page/API, when reviewing authz capability catalog, or when told "能力漏了/全接口 PEP 但没覆盖".
---

# 能力覆盖盘点

目标：不漏整块业务面。顺序固定：**菜单 → 路由 → 动作 → 能力码 → 登记 → 守卫 → 门禁**。

## 1. 列菜单

读 `src/api/frontend/shell/index.html` 的侧栏 `sb-nav`，把每个 `nav-*` 与文案记下来。
一个菜单 = 一个业务面；没有对应能力面的菜单就是缺口。

## 2. 找路由

对每个菜单找后端路由（`APIRouter(prefix=...)`）：

```bash
rg 'APIRouter\(prefix=' src/domains src/api
```

注意路由可能不在 mgmt：
- `/api/scenes`、`/api/knowledge`、`/api/autopilot`、`/api/im` → mgmt；
- `/api/pipeline`、`/api/runtime` → runtime 进程；
- `/api/obs` → insight 进程。

跨进程路由先记"调用路径未定"，不要假设 mgmt 能直接判。

## 3. 列动作

```bash
rg '@router\.(get|post|put|patch|delete)\(' src/domains/mgmt/routes/<file>.py
```

把路由按"读 / 建 / 改 / 删 / 特殊动作"归类；特殊动作（apply/copy/reveal/trigger/subscribe/pin）单独成码，不要塞进 update。

## 4. 定能力码

`<domain>.<resource>.<action>`：

- 仓库上下文 → `repo.*`；组织 → `org.*`；个人 → `self.*`；平台 → `platform.*`；
- 路由 path 没有 repo 段但业务是 repo 级（如 `/api/scenes`）→ 仍用 `repo.scene.*`，并在 `authz_global.derive` 加显式前缀映射；
- 能力目录登记到 `src/domains/authz/service.py` 的 `SEED_CAPABILITIES` 与 `CAP_LABELS_ZH`，否则页面显示兜底名。

## 5. 登记与守卫

- 每加一条能力，必须同时回答"哪个路由用它"；
- 业务路由加 `guard_repo/guard_scope`，一接口一处；
- 页面只做投影，不重复判定。

## 6. 门禁

```bash
python scripts/authz_route_coverage.py
```

必须满足：
- `unknown=0`；
- `underivable=0`（或有显式豁免）；
- shadow 启动日志 `unmapped=0` 后才能 enforce。

未映射路由的豁免要写 owner + 到期日，不能长期静默。

## 7. 验收

```bash
pytest -q tests/authz/test_authz_backfill.py tests/authz/test_authz_reconcile.py
```

再加一条业务路由实测：有权限 200、无权限 403、撤销后 1s 内失效、`decisions` 有流水。

## 反模式

- "全接口 PEP" = 能力覆盖（错：未登记码直接跳过）；
- 只扫 `guard_*` 字面量（错：无守卫路由不可见）；
- 手写 seed 当唯一真源（错：必然漏）；
- 跨进程路由默认 mgmt 可判（错：先定 GSB/嵌入路径）。