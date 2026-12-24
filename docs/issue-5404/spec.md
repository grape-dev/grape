# Spec: Issue #5404 壳页 onclick app.* 与发布产物错配的发布守卫

> 输入：Issue 评论 Spec（id 206628832，issue agent 已发布，Developability=ready）。
> 本文档为 coding 阶段落地版：范围裁剪到**源仓可守卫的部分**，发布侧动作（重建重发四台主控）由 sre 协同执行。

## 目标

1. 把「壳页 `onclick="app.X"` 引用的符号必须存在于实际下发的 app.js」固化为可执行守卫，杜绝 #5404 类「旧 html + 未重建 app.js」产物错配静默上线。
2. 守卫必须覆盖**构建产物**（`shell-dist/js/app.js`，即 `/static/js/app.js` 的真实挂载源），而不只是源码 `shell/js/app.js`——事故里源码两文件均含符号，错的是产物。
3. 前端符号对照测试（源级）落地为 node 用例并接入 CI。

## 范围

- In scope：
  - 发布流水线断言：`scripts/release_pack.py` 的 `pack_backend` 增加符号存在性校验（构建产物优先、源码回退口径与 `/static/js` 运行期挂载 resolver 一致）；
  - 产物级守卫脚本 `scripts/check_shell_inline_handlers.py`（供 CI/部署线 `--require-artifacts` 使用）；
  - 前端测试 `tests/js/test_issue_5404_shell_inline_symbols.js`（源级：解析 `shell/index.html` 全部 `onclick app.*` 对照 `shell/js/app.js` 定义集合与导出表）；
  - CI（`.github/workflows/lint.yml`）登记新 node 用例与产物级守卫步骤。
- Out of scope：
  - 四台主控的紧急重建/重发（sre 节点执行，逐台 md5 + 端口校验）；
  - #5313 的 `app is not defined` defer 竞态、`Failed to fetch` 噪声；
  - 前端 build sha / `app_version` 注入显示。

## 技术方案

### 定义集合的解析口径（关键设计）

`app.js` 是 classic script：函数以 `function X(` 声明，对外契约是 IIFE 尾部 `return {...}` 导出表 + `window.app = app`。
对照口径 = **导出表**（`window.app = app` 前最后一个 `return {...}` 的解析结果，复用 #4481 守卫已验证的解析器），导出表恒为函数定义集合的子集且是 `onclick="app.X"` 真正调用的面——比 grep `function X(` 更精确（不会被未导出的内部函数误判为可用，也不会漏判「定义了但忘导出」的 #4481 形态）。

### 三个落点

| 落点 | 时机 | 输入 | 失败语义 |
|------|------|------|----------|
| `tests/js/test_issue_5404_shell_inline_symbols.js` | CI / 本地 | 源码 `shell/index.html` + `shell/js/app.js` | 断言失败（红测试） |
| `scripts/check_shell_inline_handlers.py` | CI 构建后 / 部署线 | 产物 `shell-dist/js/**`（哨兵缺失→源码回退，与运行期 resolver 同口径） | `[FAIL]` + exit 1 |
| `scripts/release_pack.py` `pack_backend` | 打包（出包前） | 同上（复用同一解析函数，单一事实源） | `[FATAL]` + `sys.exit(1)` |
| `src/api/frontend/app/scripts/build-shell-legacy.mjs` → `shell-dist/js/build-stamp.json` | 构建 | 壳页 `index.html` 的 `app.js?v=` 与 `__I18N_CACHE_VER__` | 标记缺失 `FATAL` exit 1；产物在场时守卫/出包断言比对壳页与标记，不同批（单独覆盖 html）即 `[FAIL]`/`[FATAL]` |

## 验收标准

- [x] 前端符号对照测试合入，`node tests/js/test_issue_5404_shell_inline_symbols.js` 通过并接入 CI；
- [x] 发布流水线（release_pack）断言 onclick `app.X` 必须在 app.js 中存在，构造缺失符号可阻断出包；
- [x] 产物级守卫 `check_shell_inline_handlers.py` 支持干净 checkout（哨兵缺失→回退源码对照，结果为 `[PASS]`/`[FAIL]`，无 SKIP 态）与 `--require-artifacts`（构建后产物缺件/哨兵缺失即 `[FAIL]`）两态；
- [x] `cacheVer` 与 `app.js?v=` 同批次校验生效：构建脚本 `build-shell-legacy.mjs` 把壳页 `index.html` 的 `app.js?v=` 与 `__I18N_CACHE_VER__` 写入 `shell-dist/js/build-stamp.json`，产物在场时 `check_shell_inline_handlers.py` 与 `release_pack` 出包断言比对二者，单独覆盖 html 的发布被拒绝；
- [ ] 四台主控同源重发（sre 协同，非本 PR 范围）。

## 风险

- 断言误伤存量 onclick 符号：守卫先全量对照当前树（全绿才合入）；存量缺失按 Spec「单独列单处理」，不在本 PR 扩面。
