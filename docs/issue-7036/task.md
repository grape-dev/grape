# Issue #7036 任务拆解（Task）

> 目标合入分支：`dev-liufei` | 2026-12-16

1. [x] spec/plan/task 文档（docs/issue-7036/）。
2. [x] `tests/api/test_frontend_bundle_source_ratchet.py`：`PAGE_VER`/`INJECT_VER` 正则放宽为 8 位十六进制；FROZEN/SHIPPED 按真实树重写。
3. [x] `src/api/frontend/app/vite.config.js`：closeBundle 产出 `static-dist/bundle-manifest.json`（chunk 摘要 + 注入组摘要 + build_commit）。
4. [x] `scripts/recompute_frontend_bundle_ratchet.py`：按产物摘要写入壳页面键与 entry 注入键（幂等），重写 FROZEN/SHIPPED；产物缺失 exit 2。
5. [x] `scripts/verify_frontend_release.py`：门禁三断言（exit 0/1/2，--json，范式对齐 deploy_preflight.py）。
6. [x] `tests/api/test_verify_frontend_release.py`：三断言正/负路径 + exit 2 用例（8 条）。
7. [x] `scripts/release_pack.py`：出包前调门禁；INSTALL.md 补前端产物纪律（禁单文件替换、备份移出 viewjs）。
8. [x] 本地构建 + 跑生成器落键（壳页 4 页 26 键 + entry 7 注入键）。
9. [x] 周边守卫适配：`tests/api/test_frontend_cache_version_ratchet.py`（viewjs 键移交产物摘要口径）、`tests/js/test_app_deeplink.js`、`tests/js/test_view_ref_shadow.js`；`.github/workflows/lint.yml` 构建后加门禁步骤。
10. [x] 全量相关测试 + 自审查（5 轴 + pre-pr 增量检查）→ 提交建 PR。
