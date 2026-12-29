# Issue #6713 任务拆解（Spec v3）

- [x] 后端：删除同 project/org 混绑 403，保留可见 + 托管校验（三入口共用）
- [x] 后端：`repo_filter` 成员资格
- [x] 后端：SQL 可见性补 `scope='repo'`
- [x] 后端：`repo-options` 按 org 跨项目分组，`org_id/project_id` 仅视图过滤
- [x] 后端：`primary_repo_key` 归一与引擎注册行同步
- [x] 后端：`_resolve_cred_org_id` 统一兼容 org 口径（默认仓所属 org）
- [x] 前端：`RepoPicker` 跨项目候选，项目下拉仅筛选、不丢弃已选
- [x] 前端：创建/scope 切换/卡片添加/沙箱表单四入口接入
- [x] 测试：跨项目/跨组织绑定成功、绑定仓成员可用、非成员 + repo_filter、user scope 仅 owner、SQL scope、显式主仓、引擎同步、repo-options 分组
- [x] 回归：`test_issue_5237_credential_multi_repo.py` 保持通过

## 验证

```bash
python -m pytest \
  tests/runtime/test_issue_5237_credential_multi_repo.py \
  tests/runtime/test_issue_6713_credential_repo_boundary.py \
  tests/runtime/test_issue_277_repo_isolation.py \
  tests/runtime/test_issue_3396_repo_scope_isolation.py -q
```

前端 `npm run build` / `lint` 依赖本地 `node_modules`，当前环境未安装，未执行。