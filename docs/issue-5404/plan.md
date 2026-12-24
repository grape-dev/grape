# Plan: Issue #5404 发布守卫三落点 + 源级符号对照测试

## 切片拆解（TDD 红/绿分提交）

### 切片 1（红→绿）：源级符号对照 node 测试
- **seam**：`tests/js/test_issue_5404_shell_inline_symbols.js`，输入 = `shell/index.html`（全部 `on*="app.X("`）+ `shell/js/app.js`（导出表解析），输出 = 缺失符号集合必须为空。
- 红：先提交测试本体。当前树源码成对（含 `toggleRepoPicker`），测试天然绿——红性证明用「删导出项→红」的 fail-first 证据（同 #4481 做法，写进提交说明）；另设内置负例 fixture（内存构造缺失符号场景）保证测试自证判红能力，不依赖手工破坏源文件。
- 绿：无需改产品码（源已成对）；若发现存量缺失 → 按 Spec 单独列单，不扩面。

### 切片 2（红→绿）：产物级守卫脚本 + release_pack 接线
- **seam**：`scripts/check_shell_inline_handlers.py` 的 `collect_missing(root) -> list[str]`（纯函数，产物/源码同口径解析）；`release_pack.pack_backend` 在 static-dist 断言后调用同一函数。
- **同批次绑定**：`build-shell-legacy.mjs` 构建时把壳页 `app.js?v=` 与 `__I18N_CACHE_VER__` 写入 `shell-dist/js/build-stamp.json`；产物在场时 `collect_missing` 比对壳页与标记，不一致（单独覆盖 html）即判缺失，`pack_backend` 同步 `[FATAL]` 阻断出包。
- 红：pytest 用例（`tests/scripts/test_check_shell_inline_handlers.py`）用 tmp_path 构造「html 有 onclick app.foo、app.js 无 foo」的最小树 → 断言 collect_missing 报 foo；构造成对树 → 断言空。先跑红（脚本不存在 ImportError）。
- 绿：实现脚本 + `release_pack` 接线；接线守卫用既有源级守卫测试风格（ast/py_compile + 直接调用断言），不 mock 打包全流程。

### 切片 3：CI 登记
- `.github/workflows/lint.yml`：`Organization frontend source-level regression` 步骤追加 `node tests/js/test_issue_5404_shell_inline_symbols.js`；`Syntax gate` 步骤后追加 `python3 scripts/check_shell_inline_handlers.py --require-artifacts`（该 job 已 `npm run build`，产物在场）。

## 测试边界声明
- 产物级守卫的「干净 checkout 回退源码对照 / --require-artifacts 哨兵缺失 FAIL」两态由 pytest 直接驱动参数路径断言，不起真实 CI。
- release_pack 接线断言「缺失符号 → sys.exit(1)」用 monkeypatch ROOT 指向 tmp 树（既有测试均直接 import 脚本模块，无全流程打包依赖）。

## 提交序列
1. `test(#5404): shell inline handler 符号对照先写守卫（node 源级）`
2. `feat(#5404): release_pack 出包断言 onclick app.X 存在于 app.js + 产物级守卫脚本`
3. `test(#5404): 产物级守卫/出包断言红→绿 pytest（tmp 树负例）`
4. `ci(#5404): lint.yml 登记源级用例与产物级守卫步骤`
（2/3 为同一竖切片的实现与测试，按仓内「测试与实现同一原子变更可合并」惯例合为一次提交亦可；默认拆分，绿了就 push。）
