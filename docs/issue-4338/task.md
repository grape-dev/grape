# Issue #4338 任务拆解（Task）

> 目标合入分支：`arch-weekly-11-ljt` | Spec：`spec.md` / Plan：`plan.md`

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 基线单一来源 + 构建目标 | `browser-baseline.json`、`package.json`（browserslist/esbuild/build 链路）、`vite.config.js` target | done |
| 2 | legacy shell js 转译链路 | `app/scripts/build-shell-legacy.mjs`、`.gitignore`（shell-dist） | done |
| 3 | 运行期挂载转译产物 | `src/api/frontend_assets.py`、`spa.py`、`server_common.py`（`/static/js` 先挂） | done |
| 4 | 入口能力检测与升级提示页 | `shell/js/browser-check.js`、`shell/index.html`（提示页 + watchdog 早退） | done |
| 5 | 产物语法门禁 | `scripts/check_frontend_syntax_target.py` | done |
| 6 | 门禁接入 CI / 本地 / 部署 / 打包 | `.github/workflows/lint.yml`、`scripts/check-all.sh`、`deploy/deploy3db.sh`、`scripts/release_pack.py` | done |
| 7 | 回归测试 | `tests/api/test_issue_4338_browser_baseline.py`（11 例） | done |
| 8 | 验证与自审查 | 构建 + 门禁 + pytest + make lint + 敏感信息扫描 | done |

## 验收对照

| 验收项 | 证据 |
|--------|------|
| browserslist 与 build.target 一致 + 支持矩阵说明 | `browser-baseline.json`（含 `_syntaxTarget_note`）、门禁配置检查、`spec.md` 决策表 |
| Chrome<80 无 SyntaxError / 无 watchdog | `browser-check.js` + `window.stop()`，`test_index_html_boot_order_and_upgrade_page` + `test_browser_check_is_es5_only` |
| 产物 grep 断言命中 0 且接入 CI | `check_frontend_syntax_target.py`、lint.yml `frontend-browser-baseline` job、部署线 fail-loud |
| 能力检测生效（明确升级提示） | `#browserUpgrade` 双语提示页 + `data-browser-unsupported` |
| 基线内回归 | URL / `?v=` / chunk 名 / I18N 未改动；`make test-js` 与既有 api 测试 |