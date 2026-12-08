# Plan: Issue #4393

## 方案
1. scene_policy 扩展为可感知「场景关联仓库」白名单：
   - `ScenePolicy.allow_linked_repos`
   - `Decision.linked_repo`
   - `decide(..., linked_repos=...)` 按 `provider:owner/repo` 归一比对
2. repos 换券路由解析会话场景关联仓库：
   - `_session_scene_linked_repo_keys(user)`：session_key → task → issue → scene → linked_repos
   - `_repo_platform_token` 将集合传给 `decide`
   - 403 detail 增加 `request_id`；424 增加关联仓库未托管文案
3. 测试先红后绿：
   - kernel 授权/拒绝矩阵
   - 路由层关联仓库换券 + 非关联拒绝 + 单仓回归
   - 解析函数覆盖列优先 / advanced_options 回退 / 异常降级

## 验证
- `pytest tests/kernel/test_scene_policy.py tests/api/test_git_credential_authorization.py tests/mgmt/test_issue_4393_scene_linked_git_credential.py -q`
- `pytest tests/mgmt/test_issue_3620_takeover_git_credential.py tests/runtime/test_session_scene_scope.py -q`
- `make lint` + `python3 scripts/check-arch.py`

## 风险
- 场景解析走跨域 public 原语，异常一律降级空集合（保持原作用域）。
- takeover 分支维持仓级严格校验，不纳入关联仓库（仅 worker 会话 tk_）。