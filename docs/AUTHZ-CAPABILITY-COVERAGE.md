# auth 能力覆盖：复盘与规则

## 现象

能力目录一度只有 44 条，而菜单里的「项目场景 / 流水线 / 自动化 / 知识库 / 市场 / IM / 运行时 / 可观测性」整块没有能力码。此前却汇报过"全接口已接入 PEP"。

## 根因

1. **"接口接入 PEP" ≠ "能力已登记"**
   `authz_global` 对未登记能力只记 `unmapped` 日志然后放行；shadow 下完全看不出来。

2. **能力目录是手写 seed，不是从菜单/路由生成**
   `SEED_CAPABILITIES` 靠人补；没有做过"菜单 × 路由 × 能力"全量盘点。

3. **覆盖门禁只扫有 guard 的路由**
   `authz_capability_coverage.py` 找 `guard_repo(...)` 字面量；没有守卫的路由在它眼里不存在。

4. **自动推导按 path，跨上下文路由会推错**
   `/api/scenes` 的 repo 在 query/会话里，path 没有 `repos/{owner}/{repo}`；不显式映射就会落到 `platform.*`，再被第 1 条跳过。

5. **验收维度错误**
   按页面/角色对齐，不是按菜单盘点；每轮只修已看见的。

## 三层，必须分开说

| 层 | 含义 | 完成标准 |
|---|---|---|
| 接入 | 请求进入 PEP | 路由被中间件覆盖 |
| 登记 | 能力码在目录 | `/api/authz/capabilities` 可查 |
| 语义 | 路由/动作映射到能力 | 码与动作一致，scope 可解析 |

"全接口 PEP"只完成第 1 层；第 2、3 层不完成，等于没权限。

## 硬规则

1. **菜单 → 路由 → 能力**，每次 release 做 diff；
2. 未映射路由必须进**显式豁免清单**（owner + 到期日 + 原因），否则门禁失败；
3. 能力码以路由动作定，不按页面猜；
4. shadow 启动打印 `routes / catalog / unmapped`；enforce 前 unmapped 必须为 0。
   启动行在两处：`[AUTHZ] pep_mode=… global_mode=…`（四个进程各一次）与
   `[AUTHZ_GLOBAL] mode=… routes=… catalog=… unmapped=…`（仅 mgmt）；生效为 `off` 时必须出现在 WARNING 里；
5. 页面只投影，不单独判定。

## 检查命令

```bash
# 能力目录
curl -s "$BASE/api/authz/capabilities" -H "Authorization: Bearer $TOKEN" | jq '.items | length'

# 路由覆盖（需在 mgmt 环境跑，避免连错库）
python scripts/authz_route_coverage.py

# 对账与回填自动化测试
pytest -q tests/authz/test_authz_backfill.py tests/authz/test_authz_reconcile.py
```

## 当前结果

- dev 实测 `routes=693 catalog=81 unmapped=150`：unmapped 未清零，本轮只到 `shadow`，`enforce` 待逐模块消账后再评估；
- 能力：**66 条 / 21 个模块**（3 条 demo 码已清理）；
- 新增：`repo.scene`(7)、`repo.pipeline`(1)、`repo.autopilot`(6)、`repo.knowledge`(4)、
  `platform.scene_market`(2)、`self.im`(2)、`self.runtime`(2)、`org.observability`(1)；
- 仍需业务负责人挂守卫：这些码只是登记，未逐个路由接 PEP。

## 反模式

- "全接口 PEP 了" 当作能力覆盖完成；
- 只扫有 guard 的路由当全量；
- 手写 seed 当唯一真源；
- 跨进程（pipeline/runtime/obs）默认可被 mgmt 判定——必须先明确调用路径。

## 对账自动化

- **部署后**：`deploy3db.sh` 跑 `scripts/authz_reconcile.py --only-add --apply`，只补不删，失败只告警；
- **每日兜底**：`grape-authz-reconcile.timer` 每天 04:10 跑同一命令；
- **全量清理**：`--apply`（含撤销、个人空间非 owner 清理）只人工执行，跑前 dump；
- **业务钩子**：建组织、加成员、改角色、移除成员、删除组织时 best-effort 同步（失败不阻断，日对账兜底）。