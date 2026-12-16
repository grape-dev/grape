# Issue #7036 需求文档（Spec）

> 目标合入分支：`dev-liufei`（基线快照 `bb7b4cdd`） | 2026-12-16

## 问题

线上 `repos-view.js?v=90` 与 `repos-view.js?v=88` 同号下发过两份不同内容（备份+单文件替换留下 `.bak-*` 残留），浏览器无失效理由，#6425/#6825 线上等于未发布：

| 论断 | 实测（Issue #7036 / VOD 收敛） |
|------|------|
| `?v=` 为手写整数常量 | 壳页 `/static-vue/viewjs/*.js?v=<int>`（repos 88、dashboard 169 等），与文件内容无关 |
| 发布只替换 `static-dist/viewjs` 单文件 | 不整壳重建，无「产物 vs 源码」一致性校验 |
| 产物目录留 `.bak-*` 同名残留 | `repos-view.js.bak-20261215-1040` 与现役 chunk 并存 |

## 目标 / 非目标

**目标**：
1. chunk 缓存键（壳页 `?v=` 与 entry 运行时注入 CSS 的 `?v=`）由**产物内容摘要**（sha256 前 8 位十六进制）生成；
   边界：本目标的键 = 由产物内容派生、可复算的两类键（`/static-vue/viewjs/<chunk>.js?v=` 与 entry 注入 CSS 键）。壳页里 `/static/js/<file>.js?v=<int>`、`all-views.css?v=<int>` 一类手写常量不由产物内容派生，仍归 `tests/api/test_frontend_cache_version_ratchet.py` 的数字冻结，不在本次口径内。
2. 抬档生成器 `scripts/recompute_frontend_bundle_ratchet.py` 从「整数 +1」改为「按产物摘要写入」（幂等：源与产物未变重跑无 diff）；落键要求产物 `build_commit == HEAD`，源改动未落进产物时非 0 退出；
3. 源指纹棘轮 `tests/api/test_frontend_bundle_source_ratchet.py` 的 `PAGE_VER`/`INJECT_VER` 正则与冻结表口径放宽为 8 位十六进制，保留「源变则键必变」；解析与摘要口径抽到 `scripts/frontend_bundle_source.py`，棘轮/生成器/门禁共用；
4. 新增发布门禁 `scripts/verify_frontend_release.py` 三断言（exit 0/1/2，git 不可用归 exit 2，范式对齐 `deploy_preflight.py`）；断言②判据为 `build_commit` 等于 HEAD 或是 HEAD 的后代；
5. `scripts/release_pack.py` 出包前调门禁；发版步骤约定备份移出 `static-dist/viewjs`。

**非目标**：不改用户可见界面与业务逻辑；不做单文件替换发版；不重构 38 个视图组件。

## 命令

```
构建：cd src/api/frontend/app && npm ci && npm run build
生成器（改键+重冻）：python3 scripts/recompute_frontend_bundle_ratchet.py [--dry-run]
门禁：python3 scripts/verify_frontend_release.py [--json]
测试：python3 -m pytest -q tests/api/test_frontend_bundle_source_ratchet.py tests/api/test_verify_frontend_release.py
```

## 结构

- 壳页（git 内）：`src/api/frontend/shell/{index,admin,register,forgot}.html` 引用 `/static-vue/viewjs/<chunk>.js?v=<key>`；
- entry 源（git 内）：`src/api/frontend/app/src/views/entries/<name>.js` 运行时注入 `/static-vue/assets/` + f + `?v=<key>`；
- 产物（gitignore）：`src/api/frontend/static-dist/`（`viewjs/<chunk>.js`、`assets/`），`/static-vue` 挂载点（`src/api/spa.py`）；
- 构建入口：`vite.config.js`（rollup input 26 entry，产物 `viewjs/[name].js`）。

## 验收标准

1. 壳页 index 中 `repos-view.js?v=` 等于该产物文件 sha256 前 8 位（四台主控一致，属发版核对）；
2. 构造旧 bundle 输入运行门禁必须非 0 退出；
3. 产物目录无 `.bak-*` 残留；
4. 源未变重跑生成器无 diff；改了源未更新键时棘轮判红；
5. 现有测试全通过 + 新增用例覆盖门禁三断言。
