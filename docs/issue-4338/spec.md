# Issue #4338 需求文档（Spec）

> 目标合入分支：`arch-weekly-11-ljt` | 2026-11-25

## 问题

生产 Faro（CST 07:00–08:00 单小时）单会话 `EVzLXdpGjE`（Android 8.1 / Chrome 57）
访问 `/app/AiEquipDept/skill-registry/` 产生 **26 条 exception + 1 条 `[boot-watchdog] 页面初始化超过 30 秒`**：

- 24 条 SyntaxError 覆盖 22 个资源：`/static/js/api.js?v=38` + `/static-vue/viewjs/*.js` 21 个 chunk；
- 三类语法点：`?.`（Unexpected token .）、`??`（Unexpected token ?）、`??=`/`||=`（Unexpected token =）；
- 级联：api.js 解析失败 → `fmtLocalTime` 未定义（app.js ReferenceError）→ 30s 后 watchdog 只给「重试」，重试必然复现，整页不可用。

源码实测根因：

| 论断 | 实测 |
|------|------|
| shell 静态目录原样挂载、无转译 | `src/api/spa.py` 直接 `mount("/static", StaticFiles(frontend/shell))` |
| legacy `api.js` 含可选链 | 13 处 `?.`（475/478/502/504/524/919-942…） |
| Vue 构建无浏览器目标 | `frontend/app/vite.config.js` 无 `build.target` |
| 无浏览器基线声明 | `frontend/app/package.json` 无 `browserslist`，仓库无支持矩阵 |

## 目标 / 非目标

**目标**：建立声明式浏览器基线并让构建产物在基线上可解析；低于基线的 UA 得到明确的升级提示，而不是 30s 重试死循环。

**非目标**（后续单）：Faro 同类 SyntaxError 按资源族聚合、Faro SDK `PerformanceObserver` 兜底；IE 等 ES5 级 UA；把 shell js 重写为现代模块。

## 决策

| 决策点 | 结论 | 理由 |
|--------|------|------|
| 基线取值 | `chrome >= 80`、`safari >= 13`（Spec 建议值） | 覆盖生产主流；业务若放宽只需改 `browser-baseline.json` + `browserslist` 一处并重新构建 |
| 语法下限 | `es2019`（比基线更严） | `?.`/`??` 在 Chrome 80 才支持，但产物门禁要求在更严的 `es2019` 下把它们全部下转，任何 `<80` 的引擎都不会解析到新语法 |
| shell 兼容方式 | 构建期 esbuild 转译（不改源码） | 保留源码现代写法可读性，一次性覆盖现有 13 处可选链及后续新增 |
| 产物落地位置 | `frontend/shell-dist/js/`（gitignore），`/static/js` 挂它 | 不复制 html/img/locales，避免两份真相；URL 与 `?v=` 机制不变 |
| 低于基线 UA | 入口能力检测 + 升级提示页 + `window.stop()` | 提示页是 Spec 建议方案；`stop()` 保证后续脚本根本不加载 → 不产生 SyntaxError |

## 验收标准

- [x] `browserslist` 与 `build.target` 落地且一致（`browser-baseline.json` 单一来源），门禁机械断言；
- [x] 低于基线 UA（Chrome 57）：入口给出「浏览器版本过低」双语提示页，后续脚本不加载（无 SyntaxError），不再出现 30s「重试」；
- [x] 构建产物（`static-dist/viewjs/**`、`static-dist/assets/**`、`shell-dist/js/**`）grep 断言 `?.`/`??`/`??=`/`||=`/`&&=` 命中 0，并接入 CI（`.github/workflows/lint.yml` 新 job 真实构建后再断言）；
- [x] 基线内 UA（Chrome 80+/Safari 13+）行为不变：URL、`?v=`、chunk 名、I18N 与样式链路均未改动；
- [x] 回归测试与既有门禁通过。

## 已知取舍

- 低于基线的 UA 不再渲染半截界面，而是升级页；`window.stop()` 会让文档停在 loading 状态（升级页本身已完整渲染，这是刻意的）。
- 入口能力检测本次只接在主壳 `shell/index.html`（验收路径：工作台首页 + skill-registry）。`admin.html` / `register.html` / `forgot.html` 同样消费 `/static/js/api.js`，但不在本单验收面内，复用同一检测脚本与提示页块即可覆盖（后续单）。
- `shell-dist` 是构建产物：部署线与发布包都做了 fail-loud 校验，未构建的 checkout 会回退源码（页面可用但不兼容），这是有意的降级而非静默。