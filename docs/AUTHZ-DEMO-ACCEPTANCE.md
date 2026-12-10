# auth 能力演示与接入验收标准

面向业务负责人：怎么证明"能力已经接入 auth"，以及演示怎么跑。

## 1. 演示

### 前置

- 演示账号需有 `org.role.grant`、`org.member.grant`（组织 owner/admin）；
- 有一个真实仓库，用于 repo 作用域；
- 密码只放环境变量，不写进命令历史/文档。

### 运行

```bash
export GRAPE_BASE_URL=http://<mgmt>:38080
export GRAPE_DEMO_USER=<账号>
export GRAPE_DEMO_PASSWORD=<密码>
export GRAPE_DEMO_ORG=<organization.id>
export GRAPE_DEMO_REPO=<repo_name>

python scripts/authz_demo.py --capability repo.issue.update --api-key-demo
```

脚本自动执行并清理：

| 步骤 | 期望 |
|---|---|
| 登录 | 拿到 token |
| 能力目录 | 返回 ≥1 条，且 `repo.issue.update` 存在 |
| 建自定义角色 | 成功（`demo-<ts>`） |
| 建 demo 主体 | 普通 human（非 owner/admin），避免管理员包掩盖撤销 |\n| 授权 | `grape:demo-*` @ `org:<org>/repo:<repo>`（写能力） |
| effective | `allow=true`，带 `reason_zh` |
| 撤销 | `allow=false`，带拒绝原因（默认档只有读，不含写） |
| API Key（可选） | `key:<id>` 能力项生效，随后清空 |
| 清理 | 绑定/角色删除 |

退出码 `0=PASS`，`1=FAIL`。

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

页面只决定"可见/可点/置灰"，不单独做判定：

```js
can("repo.issue.close", scope) ? enableButton() : grayButton()
```

### 2.4 本地自测

```bash
curl -G "$BASE/api/authz/effective" \
  -H "Authorization: Bearer $TOKEN" \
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
- 当前 `GRAPE_AUTHZ_GLOBAL=shadow`，验证完可设 `off` 或移除 `authz_global.install(app)`；
- 全接口 PEP 的自动推导只用于 shadow 覆盖统计；业务接入仍以显式守卫为准，避免 scope 推导错误。

'## 5. 可视化演示页 `/authz-demo`

只读，不写数据，适合投屏：

- ① 能力目录（按模块分组，读/写标签）
- ② 预置角色边界矩阵
- ③ 判定模拟器（主体 + 能力 + 范围 → ALLOW/DENY + reason）
- ④ API Key 绑定的能力项（只读）
- ⑤ 业务接入代码与验收三步

**验证结束后删除（三处一起删）：**

1. `src/api/frontend/shell/authz-demo.html`
2. `src/api/authz_demo_page.py`
3. `src/api/grape_server.py` 里的 `from src.api import authz_demo_page` / `app.include_router(authz_demo_page.router)`

然后重启 mgmt 即可，`/authz-demo` 会回到 404（不再被 SPA 兜底）。

## 6. 演示现场建议'

1. 打开 `/org-permissions`：展示角色、能力项、API Key；
2. 跑 `authz_demo.py`：展示 allow → revoke → deny；
3. 打开 `/api/authz/decisions`：展示审计流水；
4. 最后说明："业务只需加一处守卫 + 一个能力码，其余由 auth 统一判定。"