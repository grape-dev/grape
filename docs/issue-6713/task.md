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
- [x] 回归：`test_issue_5237_credential_multi_repo.py` 保持通过（3 条 chat-default 基线失败与本需求无关，dev-ch 基线同样失败，其余全绿）
- [x] 复审整改：托管判定批量查询、org 归一单源（删除 `_org_sentinel`）、`RepoPicker` 失败态+日志、重复 `credential_repo_keys` 读取合并

## 验证

```bash
python -m pytest \
  tests/runtime/test_issue_5237_credential_multi_repo.py \
  tests/runtime/test_issue_6713_credential_repo_boundary.py \
  tests/runtime/test_issue_277_repo_isolation.py \
  tests/runtime/test_issue_3396_repo_scope_isolation.py -q
# 结果：88 passed / 3 基线失败（chat default 用例在 dev-ch 基线同样失败）

python -m pytest \
  tests/api/test_frontend_bundle_source_ratchet.py \
  tests/api/test_frontend_cache_version_ratchet.py \
  tests/api/test_i18n_locale_cache_ratchet.py \
  tests/api/test_repo_picker_personal_sentinel.py \
  tests/api/test_openapi.py -q
# 结果：29 passed

python3 scripts/check-arch.py            # RESULT: PASS
python3 scripts/check-i18n-keys.py      # 各语言键集一致 PASS
python3 scripts/check_frontend_syntax_target.py  # 产物未构建，跳过产物语法扫描
```

前端 `npm ci` / `npm run build` / `lint` 依赖本地 `node_modules`，当前工作区未安装
`node_modules` 且离线，未执行本地构建；前端改动通过源指纹/缓存版本/语言包指纹/OpenAPI
契约产物棘轮测试与静态校验覆盖。