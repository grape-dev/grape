# Issue #8032 — 方案设计与任务拆解

## 方案
1. 在 `src/domains/runtime/a2a_repo_scope.py` 新增 `normalize_a2a_repository(value)` 与
   `InvalidRepositoryError`：
   - 去除首尾空白，识别可选 `provider:` 前缀并剥离得到 path；
   - provider 走合法标识白名单（拒绝 `.`/`..`、空白、控制字符、斜杠）；
   - path 委托 `validate_repo_path` 做段级/字符/长度校验，并保留首尾斜杠与额外冒号拒绝；
   - 返回带原前缀的规范化字符串，非法抛 `InvalidRepositoryError`。
2. `src/domains/runtime/a2a_dispatch.py` 与 `src/domains/runtime/routes/webhook.py`
   三处 early 校验改用该 helper，非法统一返回 400 `invalid_repository`，错误文案说明
   至少 `owner/repo` 且允许嵌套命名空间。
3. `src/domains/runtime/routes/issues.py` `_a2a_identity` 的缺省 owner 推断改用
   `split_owner_repo` 按 provider 方言切分，显式 `account`（用户账号）仍优先。
4. `issues_center.py` 发布 SRE 派发、`routes/tasks.py` next_hop、
   `routes/events.py` 人工补发同统一改用 `split_owner_repo`。
5. 事件变更入口 `_a2a_mutate_event` 保持原宽松校验与错误优先级不变。
6. 新增测试矩阵：多级路径、带前缀 repo_key、非法值矩阵、`handoff_issue → _dispatch_a2a`
   链路与 `_a2a_identity` 嵌套 owner 推断。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 校验时机 | 剥离 `provider:` 前缀后校验 path | 原顺序误拒带前缀 repo_key |
| 段数约束 | ≥2 段 | 兼容 GitLab 嵌套命名空间 |
| 路径安全 | 拒绝空段、`.`/`..`、含空白段与多余冒号 | 防止畸形路径与路径穿越 |
| owner 推断 | 复用 `split_owner_repo` | 按 platform card 方言，避免平台字面量 |

## 任务拆解
- [x] 新增 `normalize_a2a_repository` helper 与 `InvalidRepositoryError`
- [x] 替换 `POST /api/a2a` early 校验
- [x] 替换 `GET /api/a2a/status`、`POST /api/a2a/base-sha/resolve` 校验
- [x] 修正 `_a2a_identity` owner/account 推断
- [x] 新增嵌套命名空间与非法值测试矩阵
- [x] 运行相关测试、lint 与门禁电池
