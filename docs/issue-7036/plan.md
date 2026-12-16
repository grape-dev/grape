# Issue #7036 方案设计（Plan）

> 目标合入分支：`dev`（基线 `791ea99e`） | 2026-12-16

## 核心决策

**键值口径**：`?v=<sha256(产物文件字节) 前 8 位十六进制>`。
- 页面键（壳页 `<script src="/static-vue/viewjs/<chunk>.js?v=K">`）→ `K = sha256(static-dist/viewjs/<chunk>.js)[:8]`；
- 注入键（entry 源 `link.href = '/static-vue/assets/' + f + '?v=K'`，一个常量作用于该 entry 注入的全部 CSS）→ `K = sha256(注入 CSS 产物文件按路径排序拼接)[:8]` —— 任一注入产物内容变化即失效。

**职责分层**（谁在什么时机算什么）：
1. **构建期（vite closeBundle，`src/api/frontend/app/vite.config.js`）**：产物落盘后产出 `static-dist/bundle-manifest.json` —— `build_commit`（git HEAD）与构建时间。产物摘要不落 manifest：门禁与生成器都从 `viewjs`/`assets` 产物直接复算，manifest 只负责回答「这批产物由哪个 commit 构建」。manifest 随构建产物进入发布包，是门禁断言②的输入。
2. **抬档期（`scripts/recompute_frontend_bundle_ratchet.py` 重构）**：读产物（直接读文件，不依赖 manifest），把壳页每个 chunk 的 `?v=` 与 entry 注入 `?v=` 替换为摘要；幂等（已是目标值则 no-op）；随后按真实树重写 FROZEN/SHIPPED。落键前提：产物目录存在；manifest `build_commit == HEAD`；源指纹相对 FROZEN 已变且源改动未提交、页面键却没动时非 0 退出（否则落键会把棘轮由红改绿）。
3. **守卫期（棘轮测试，无产物环境可跑）**：`PAGE_VER`/`INJECT_VER` 正则从 `(\d+)` 放宽为 `([0-9a-f]{8})`；FROZEN/SHIPPED 冻结 (摘要键, 注入摘要键, 源指纹, 源清单)。源变了没重跑「构建+生成器」→ 页面键未变 + FROZEN 源指纹失配 → 红。两机制合起来即「源变则键必变」。解析口径与摘要算法在 `scripts/frontend_bundle_source.py`，棘轮、生成器、门禁共用同一份实现。
4. **发布期（`scripts/verify_frontend_release.py` 新增，exit 0/1/2）**：三断言：
   - ① 键与产物绑定：壳页每个 `viewjs/<chunk>.js?v=K` 必须等于产物 sha256[:8]；产物 chunk 内每个 `/static-vue/assets/…?v=K'` 注入键必须等于对应注入 CSS 产物组合摘要（缺产物/键非 8 位十六进制/不匹配均 FAIL）。边界：只覆盖由产物内容派生的两类键，壳页里 `/static/js/<file>.js?v=<int>` 一类手写常量归 `test_frontend_cache_version_ratchet.py` 的数字冻结；
   - ② 产物不旧于源码：`static-dist/bundle-manifest.json` 的 `build_commit` 必须等于 HEAD 或是 HEAD 的后代（`git merge-base --is-ancestor HEAD <build_commit>`）；manifest 缺失/损坏/无 build_commit FAIL；
   - ③ 无备份残留：产物根递归无 `.bak-*` 文件。
   exit 2 = 参数/环境错误（产物根不存在、git 不可用）；exit 1 = 断言未过；`--json` 机器可读（对齐 `deploy_preflight.py` 的 Check/JSON 范式）。
5. **出包（`scripts/release_pack.py`）**：`pack_backend` 的 static-dist 就绪检查（R-2）之后调门禁，非 0 即 FATAL 中止出包。

## 幂等与确定性的前提

生成器幂等依赖「同一源树构建两次产物字节一致」——rollup/esbuild 按内容确定输出（仓内 CI 已以同一口径复算产物断言，`check_frontend_syntax_target.py --require-artifacts`）。若产物不确定，门禁当红（键对不上），属第一现场暴露而非静默。

## 改动清单

| 文件 | 改动 |
|------|------|
| `src/api/frontend/app/vite.config.js` | closeBundle 追加：写 `static-dist/bundle-manifest.json`（`build_commit` + `built_at`） |
| `scripts/frontend_bundle_source.py` | 新增：vite entry / import 递归 / 注入清单解析与源指纹，缓存键摘要算法（`digest8` / `inject_digest`）——棘轮、生成器、门禁共用 |
| `scripts/recompute_frontend_bundle_ratchet.py` | 重构：按产物摘要写入（页面键+注入键），幂等，重写两表；`build_commit != HEAD` 或源改动未落进产物即非 0 退出 |
| `tests/api/test_frontend_bundle_source_ratchet.py` | `PAGE_VER`/`INJECT_VER` 正则放宽为 8 位十六进制；解析改为复用 `scripts/frontend_bundle_source.py`；FROZEN/SHIPPED 由生成器按摘要键重写；断言语义不变 |
| `scripts/verify_frontend_release.py` | 新增门禁三断言，exit 0/1/2，`--json` |
| `tests/api/test_verify_frontend_release.py` | 新增：三断言各正/负路径（旧产物用真实 HEAD~1）+ exit 2（产物根缺失 / git 不可用）+ `--json` 输出 |
| `scripts/release_pack.py` | `pack_backend` 前端产物检查后调门禁（非 0 中止）；INSTALL 发版步骤补「门禁先行 + 备份移出 viewjs」 |
| `src/api/frontend/shell/*.html`（4 页 26 键） | `?v=` 由整数替换为产物摘要（由生成器写入） |
| `src/api/frontend/app/src/views/entries/*.js`（7 处注入键） | 注入 `?v=` 由整数替换为注入 CSS 组摘要（由生成器写入） |

## 测试策略

- 棘轮：`test_frontend_bundle_source_ratchet.py`（现有两条 + 冻结表口径更新后必须绿）；
- 门禁单测：tmp_path 造小型产物树 + 壳页 + manifest，覆盖：健康树 exit 0 / 键不匹配（旧 bundle / 手写整数键）exit 1 / 注入键不匹配 exit 1 / build_commit=真实 HEAD~1（旧产物出包）exit 1 / manifest 缺失 exit 1 / `.bak-*` 残留 exit 1 / 产物根不存在 exit 2 / git 不可用 exit 2；
- 回归：`python3 -m pytest -q tests/api/test_deploy_preflight.py tests/api/test_issue_5486_release_pack_org_skills.py`（确认 release_pack 改动不破坏现有断言）。
