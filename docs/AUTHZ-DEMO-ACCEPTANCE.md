# auth 能力接入验收标准

面向业务负责人：怎么证明“能力已经接入 auth”，以及如何完成验收。

## 1. 验收方式

独立演示脚本与可视化演示页已随仓库清理策略移除；验收使用运行中的 mgmt 服务接口完成，
或直接运行仓库内 authz 自动化测试：

```bash
pytest -q tests/authz/test_authz_backfill.py tests/authz/test_authz_reconcile.py
```

## 2. 业务接入示例

### 2.1 声明能力

能力码 `<domain>.<resource>.<action>`，例如：

```
repo.issue.close
org.member.grant
```

当前阶段在 `src/domains/authz/service.py::SEED_CAPABILITIES` 登记；后续由路由声明自动收录。

### 2.2 接口挂守卫

```python
from src.api.authz_pep_guard import guard_repo, guard_scope

@router.post("/issues/{number}/close")
def close_issue(owner: str, repo: str, number: int,
                user: dict = Depends(get_current_user_or_api_key)):
    guard_repo(user, "repo.issue.close", owner, repo)
    ...
```

- `guard_repo` 自动把 `owner/repo` 解析成 `org:<id>/repo:<name>`；
- 判定失败：`403 PERMISSION_DENIED`；
- auth 不可用：`503 AUTHZ_UNAVAILABLE`（不能混成 403）。

### 2.3 页面投影（可选）

页面只决定“可见/可点/置灰”，不单独做判定：

```js
can("repo.issue.close", scope) ? enableButton() : grayButton()
```

### 2.4 本地自测

```bash
curl -G "$BASE/api/authz/effective" \
  -H "Authorization: Bearer ***" \
  --data-urlencode "subject=grape:$UID" \
  --data-urlencode "capability=repo.issue.close" \
  --data-urlencode "scope=org:$ORG/repo:$REPO"
```

期望：接入前 `allow=false`；接入后 `allow=true`；撤销后 1s 内变回 `false`。

## 3. 验收标准

业务负责人逐项打勾：

- [ ] 能力码在 `/api/authz/capabilities` 中存在，且模块正确；
- [ ] 接口有且只有一处守卫，能力码与动作一致；
- [ ] 有权限 → 200；无权限 → 403，`reason` 可解释；
- [ ] 撤销后 ≤1s 失效；
- [ ] 默认档不误伤：org 成员只读能力可用，写能力仍需显式授权；
- [ ] `service` / API Key 不吃默认档，必须显式授权；
- [ ] 审计：`/api/authz/decisions` 能看到本次判定；
- [ ] shadow 阶段不改变业务结果（只记录）；
- [ ] 页面按钮投影与接口判定一致（不能按钮可见但接口 403）。

## 4. 边界

- `/api/authz/*`、`/api/admin/*`、登录/回调、静态资源、内部总线不进入全接口 PEP；
- 全接口 PEP 的自动推导只用于 shadow 覆盖统计；业务接入仍以显式守卫为准，避免 scope 推导错误。

## 5. 演示现场建议

1. 打开 `/org-permissions`：展示角色、能力项、API Key；
2. 调用 `/api/authz/effective`：展示 allow → revoke → deny；
3. 打开 `/api/authz/decisions`：展示审计流水；
4. 最后说明：“业务只需加一处守卫 + 一个能力码，其余由 auth 统一判定。”
