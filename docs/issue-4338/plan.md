# Issue #4338 方案设计（Plan）

> 目标合入分支：`arch-weekly-11-ljt` | 相关 Spec：`docs/issue-4338/spec.md`

## 改动面

| 层 | 文件 | 作用 |
|----|------|------|
| 基线声明 | `src/api/frontend/app/browser-baseline.json` | 单一来源：`browserslist` + `syntaxTarget: es2019` |
| 基线声明 | `src/api/frontend/app/package.json` | `browserslist`（与 baseline 一致）、`esbuild` devDependency、build 链路加 shell 转译 |
| 构建 | `src/api/frontend/app/vite.config.js` | `build.target = BROWSER_BASELINE.syntaxTarget`（viewjs / assets 同步下转） |
| 构建 | `src/api/frontend/app/scripts/build-shell-legacy.mjs` | esbuild 把 `shell/js/**`（含 `vendor/**`）转译到 `shell-dist/js/**` |
| 运行期 | `src/api/frontend_assets.py` | 解析 `/static` 与 `/static/js` 根（优先构建产物，回退源码） |
| 运行期 | `src/api/spa.py`、`src/api/server_common.py` | `/static/js` **先于** `/static` 挂载（Starlette 按注册顺序匹配） |
| 入口 | `src/api/frontend/shell/index.html` | 升级提示页 + 能力检测脚本（先于业务脚本）+ watchdog 早退 |
| 入口 | `src/api/frontend/shell/js/browser-check.js` | ES5 能力检测：不支持则揭示提示页并 `window.stop()` |
| 门禁 | `scripts/check_frontend_syntax_target.py` | 配置一致性 + 产物语法扫描（`.js/.mjs/.cjs`，含 vendor；字符串/注释/正则先剥离） |
| 门禁 | `.github/workflows/lint.yml`、`scripts/check-all.sh`、`deploy/deploy3db.sh` | CI 构建后断言、本地门禁、部署 fail-loud |
| 打包 | `scripts/release_pack.py` | `shell-dist/js/api.js` 缺件 FATAL（与 static-dist 同口径） |
| 忽略 | `.gitignore` | `src/api/frontend/shell-dist/` |
| 测试 | `tests/api/test_issue_4338_browser_baseline.py` | 基线一致性 / 转译产物 / 挂载顺序（含 TestClient 行为级）/ 入口检测 / 扫描器 / 产物哨兵 |

## 关键实现

### 1. 产物语法下限为什么是 `es2019` 而不是 `chrome80`

`chrome80` 支持 `?.`，若以其为 target，产物仍会出现 `?.`，本单门禁（`?.`/`??` 命中 0）就
永远过不了，Chrome 57 也仍然解析失败。`es2019` 让 esbuild/rolldown 把 `?.` `??` `??=`
`||=` `&&=` 全部下转（实测 `static-dist/viewjs` 与 `shell-dist/js` 命中 0），是「基线声明
（chrome>=80/safari>=13）+ 更严语法面」的组合；基线仍是业务口径，语法面只是比它更保守。

### 2. `/static/js` 单独挂载而不是整体镜像 shell

复制整个 shell（7.3MB，html/img/locales/vendor）会制造两份真相，且 deploy 的
「只镜像 index.html + 产物」语义被打散。改为只转译 `js/`，其余资源仍归 shell：
`resolve_frontend_static_dirs()` 返回 `(static_dir, static_js_dir)`，`/static/js` 先挂
`shell-dist/js`，`/static` 仍挂 `shell`。Starlette 前缀匹配取注册顺序，因此两处挂载点
（`spa.py` 装配 / `server_common.attach_frontend`）都必须把 `/static/js` 放在前面，门禁
`check_frontend_syntax_target.py` 直接对源码断言行号顺序，测试行为级断言用 TestClient 覆盖。

### 3. 低于基线 UA 的路径（不再产生 SyntaxError）

`index.html` 在 body 顶部渲染隐藏的 `#browserUpgrade` 提示页，紧跟一个 **非 defer 的 classic
script** `browser-check.js`（纯 ES5）：

1. `new Function('try { throw 1; } catch { return true; }')`（ES2019 可选 catch 绑定）——
   编译失败即引擎不支持；探测集必须等于产物实际所需（已转译到 es2019），不能再探
   ES2020/ES2021，否则基线内的 Chrome/Edge 80-84、Safari 13.1-13.3 会被误判拦截；
2. 再探 `Promise` / `URLSearchParams` / `Array.prototype.flat`；并补齐
   `Array.prototype.at` / `String.prototype.at`（ES2022 运行期 API，转译不降级）；
3. 失败 → 去掉 `hidden`、打 `data-browser-unsupported`、`window.stop()`。

`window.stop()` 让解析器停在当前脚本之后：后续 `api.js`、`app.js`、`viewjs/*` **根本没被
请求**，因此不会刷 24 条 SyntaxError，watchdog 定时器也不会注册（另有
`__GRAPE_BROWSER_UNSUPPORTED__` 早退作为双保险）。基线内 UA 只多一次同源静态请求（~1.8KB，
`no-cache` 复验），业务链路与 `?v=` 语义不变。

### 4. 门禁的扫描口径

朴素 `grep '?.'` 会把文案/字符串/正则里的 `?.` 当命中（Spec 已列该风险）。门禁先做字面量剥离：
`//`、`/* */`、单双引号字符串、模板字面量、正则字面量（启发式：前一个有效字符/关键字）→ 再匹配
`??=`（最长优先）→ `||=`/`&&=` → `??`（排除 `??=`、`??.`）→ `?.`（排除 `1?.5` 这种三元+小数）。
vendor 也是线上实际下发资源（`marked.min.js` 含 `?.`/`??`），同样参与转译并被扫描，
不能再豁免；产物扫描后缀覆盖 `.js/.mjs/.cjs`。

产物缺失时默认 SKIP（开发机无需先构建）；`--require-artifacts` 时按每个产物根的哨兵
文件（`shell-dist/js/api.js`、`browser-check.js`、`static-dist/index.html`）分别断言 FAIL ——
不能因为 `static-dist` 存在就放过缺失的 `shell-dist`。CI 与部署线都在**构建之后**调用它。

## 风险与对策

| 风险 | 对策 |
|------|------|
| 有 UA 支持 `?.` 但缺其它 API → 误判为不支持 | 探测项收敛到「我们真要下发的新语法」+ 两个 Bootstrap 依赖的 API；探测失败只影响旧引擎 |
| `window.stop()` 让文档停在 loading | 升级页在 stop 之前已完整渲染并样式化；刻意不做软重试（Spec 要求不给「重试」死循环） |
| shell-dist 未构建的 checkout | 回退源码（页面可用但不兼容）；deploy/release_pack 均 fail-loud，CI 构建后断言 |
| 转译改变 shell 全局契约 | 不设 `format`（保持 classic script），只下转语法；`?v=` 不变；vendor 一并转译并受门禁约束；`make test-js` + 既有 shell 回归跑绿 |

## 验证

```bash
cd src/api/frontend/app && npm ci && npm run build          # vue 产物 + shell 转译
python3 scripts/check_frontend_syntax_target.py --require-artifacts
python3 -m pytest tests/api/test_issue_4338_browser_baseline.py -q
make test-js
```