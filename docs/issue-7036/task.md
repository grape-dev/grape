# Issue #7036 任务拆解（Task）

> 目标合入分支：`dev`（基线 `791ea99e`） | 2026-12-16

1. [x] spec/plan/task 文档（docs/issue-7036/）。
2. [x] `tests/api/test_frontend_bundle_source_ratchet.py`：`PAGE_VER`/`INJECT_VER` 正则放宽为 8 位十六进制；FROZEN/SHIPPED 按真实树重写。
3. [x] `src/api/frontend/app/vite.config.js`：closeBundle 产出 `static-dist/bundle-manifest.json`（build_commit + built_at；产物摘要由门禁从产物复算，不入 manifest）。
4. [x] `scripts/recompute_frontend_bundle_ratchet.py`：按产物摘要写入壳页面键与 entry 注入键（幂等），重写 FROZEN/SHIPPED；产物缺失 exit 2，产物 build_commit≠HEAD 或源改动未落进产物时非 0 退出。
5. [x] `scripts/verify_frontend_release.py`：门禁三断言（exit 0/1/2；git 不可用 exit 2，--json，范式对齐 deploy_preflight.py）。
6. [x] `tests/api/test_verify_frontend_release.py`：三断言正/负路径（旧产物用真实 HEAD~1 构造）+ exit 2 用例。
7. [x] `scripts/release_pack.py`：出包前调门禁；INSTALL.md 补前端产物纪律（禁单文件替换、备份移出 viewjs）。
8. [x] 本地构建 + 跑生成器落键（壳页 4 页 26 键 + entry 7 注入键）。
9. [x] `scripts/frontend_bundle_source.py`：entry/import/注入清单解析与摘要算法（`digest8`/`inject_digest`），棘轮、生成器、门禁共用同一份实现。
10. [x] 周边守卫适配：`tests/api/test_frontend_cache_version_ratchet.py`（viewjs 键移交产物摘要口径）、`tests/js/test_app_deeplink.js`、`tests/js/test_view_ref_shadow.js`；`.github/workflows/lint.yml` 构建后加门禁步骤。
11. [x] 全量相关测试 + 自审查（5 轴 + pre-pr 增量检查）→ 提交建 PR。
