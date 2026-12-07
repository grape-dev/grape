# 插件市场（PR #2871）功能与内容复审证据 — evidence-v2

- 方法：不再只看样式——逐功能点真实调用后端（TestClient + sqlite + 存储/来源门控打桩），
  请求形状按 `PluginMarketView.vue` 页面实际发送的契约构造；前端侧源码 + 实构建产物核验。
- 脚本：`plugin_market_functional.py`（41 项检查，38 PASS / 3 FAIL——3 个 FAIL 均为同一真实缺陷，
  如实保留）；原始输出：`plugin_market_functional_run.log`。
- 环境：本地 `<repo>/data/test_sessions.db`，网络/存储打桩，不触生产/远端。
- 既有门禁：插件域 pytest 190 用例全绿（含 upload/list/detail/search/like/wizard/scope/5490/5430/5431/1089 系列）。

---

## 缺陷清单（按严重度）

### P0-1 插件页每次挂载抛 ReferenceError；深链功能整体失效（#5515 回归）

- 现象：`PluginMarketView.vue:2233` 调用 `openInitialPlugin()`，但该函数在组件内**无定义**
  （全 src 树唯一一处出现即该调用点；`defineProps({ initialPluginName })` 亦不存在）。
- 根因：merge `78f1278ed`（dev → weekly-13-zrr 冲突解决）丢掉了 0ef6165f1 引入的
  `defineProps` + `openInitialPlugin` 实现，只保留了 onMounted 里的调用。
  后续「详情整页化」系列 commit 均在其后，无人发现。
- 产物证据：`npm run build:vue` 实构建 → `static-dist/viewjs/plugins.js` 中 `openInitialPlugin`
  恰 1 处（作为未解析全局调用），`deeplink_not_found` 词条 0 处（语言包仍在，成孤儿键）。
  构建器（rolldown）对未解析标识符不告警，静默产出坏包 → lint/棘轮全绿（这正是「只看样式
  会漏掉」的类型）。
- 用户影响：`/#plugins=<name>` 深链不再打开详情抽屉；每次进入插件页控制台抛
  `ReferenceError: openInitialPlugin is not defined`（列表本身仍渲染——loadAll() 先于抛点执行）。
- 佐证：老壳 `shell/js/app.js` 仍按契约透传 param（`renderPlugins(param)`，注释「供按插件名深链打开详情抽屉」），
  即入口活着、Vue 侧断链。

### P1-2 详情页消费 B1 manifest，A1 权威清单（plugin_json）全程未被使用 → 凭据/参数/安装三条链失真

- 后端契约（by-id 路由 + #5430）：`detail.manifest` = B1 投影；`detail.plugin_json` = 包内
  A1 原文（credentials/adapters/commands/bundled_skills 只在 A1）。
- 页面实际行为（源码核验）：
  - 凭据段 `parseManifestCreds(manifestObj(detail))` 解析 B1 → 恒显示
    「manifest 未声明凭据，可自由添加」，**A1 声明的 MY_TOKEN 永不出现**；
  - 参数段 `parseManifestParams(manifestObj(detail))` 解析 B1 → 恒显示
    「manifest 未声明运行参数」；
  - 安装按钮 `doInstallConfirm` 把 `JSON.parse(detail.manifest)`（B1）POST 给
    `/api/plugins/install` —— 实测对照（本地探针）：
    - 以 B1 安装：registry 行 `credentials_json=[]`、bundled 空；
    - 以 A1 安装：`credentials_json=[{key:MY_TOKEN,required:true}]`。
    即**市场详情页的「安装」装出的是缺凭据/缺命令面的插件**，而路由 description 明言
    「caller passes them from the package's A1 plugin_json」。

### P1-3 凭据保存端点静默丢弃全部键（repo 档场景必现）

- 实测（功能脚本 C1-C4，FAIL 如实记录）：repo 档市场插件（双清单包，A1 带
  `credentials:{MY_TOKEN:{required,inject}}`）装好后
  `POST /api/plugins/{name}/credentials` `{"config":{"MY_TOKEN":"secret-1","FREE_KEY":"nope"}}`
  → 200 `{"message":"凭据已保存","configured_keys":[]}`。
- 机制（源码）：save 端点用**无上下文** `get_plugin(name)`（对 repo/user 档返回 None，
  实测探针证实），回落市场 B1 manifest（按设计无 credentials）→ `declared_keys=∅`
  → `cleaned={}` → 全部键被丢弃；GET 端点带 repo 上下文能读到声明，永远 `complete:false`。
- 用户影响：详情页凭据输入 → 保存 → toast「凭据已保存」→ 实际一个键都没存。
  连带 P1-2 后，A1 声明链路在页面端完全不可用。

### P1-4 安装弹窗 scope 下拉空置且默认提交隐形 scope=user

- 源码：430bbf573 移除「个人插件」页签与弹窗 user 选项后，`openInstall` 仍按
  `tab!=='repo'→scope:'user'` 缺省（PluginMarketView.vue:1736）。official 页签下点安装：
  AGSelect（原生 select）选项只有 `repo`，值为 `user` → **下拉显示空白**；用户直接点
  「安装」→ 以不可见的 scope=user 装到个人档（后端实测 200，installed 列表 scope=user）。
- 上传弹窗同款遗留（openUpload 同一表达式；当前入口仅 repo 页签可达，暂不可触发）。

### P2-5 自由行凭据：PUT /settings/credentials {provider,config} 为静默 no-op

- 实测：PUT 返回 200「凭据已更新」，但 `UpdateCredentials` 模型无 `provider`/`config` 字段
  （pydantic 忽略未知字段）→ `user_credentials` 无 `plugin:{name}` 行（脚本 C6 断言细节）；
  且引擎侧 `engine/service.py:2020` 显式排除 `plugin:*` provider 上行 env。
- 页面 toast「已保存；自由行凭据待后端迁移，本次会话生效」——半诚实（会话标记属实，
  「已保存」对一个实际不生效的写入是误导）。另若 PUT 被内测白名单拦截（403），
  `Promise.all` 连带把已成功的声明键保存也报成「凭据保存失败」。

### P2-6 上传弹窗「来源仓库（可选）」与后端契约矛盾

- zh/en 词条：`source_repo_label = 来源仓库（可选）`、`source_ref_label = 来源 commit（可选…）`。
- 后端实测：scope=repo 上传未带 source_repo+source_ref → 400
  `PLUGIN_SOURCE_REQUIRED`「仓库作用域插件上传必须声明 source_repo 与 source_ref」。
- 上传按钮只在 repo 页签出现 → 所有上传用户都会撞上这组被 UI 标注为可选的必填字段。

### P3（低）杂项

- 详情加载失败空态是裸 `—`（非 403 时无解释文案）。
- KEY_DEFAULTS 兜底文案中英混排（scope_official='Official plugins' vs 其余中文）；
  wizard.* 兜底全英文——语言包缺失时呈双语混杂。
- 向导命令名显示为规范化小写（listPets→listpets），与 operationId 原文不一致（观感）。
- 孤儿键：`deeplink_not_found`（语言包有、代码已不引用）、`detail.scope/certified_by` 未用。

---

## 通过面（如实）

- 主链路：列表/分类/搜索（match_reason）/详情（manifest+zip_url+plugin_json）/点赞/
  版本族+回滚/上传（L0 门禁 + 结构化错误清单 + 坏 zip 400）/卸载 —— 全部符合契约（A0-A14）。
- 鉴权：匿名 401；repo 档安装/队列跨仓 403；详情非成员 403（A9/B4/E3）。
- 向导：convert 三源结构化（http 源被 https 门禁拒、命令裁剪、包 base64、L0 自检、
  生成包可直接过 validate-package）（D1-D6）。
- i18n zh/en 键集一致（184 键）；i18n usage 检查绿；插件域 pytest 190 绿。

## 结论

不满足对外上线标准：P0-1（页面运行时错误 + 深链回归）与 P1-2/3（凭据/参数/安装三条
功能链失真）均为用户可感知的功能性缺陷；P1-4/P2-6 为内容与契约不一致。
样式/结构层面（此前多轮修复对象）已达标——本轮证明问题集中在内容与功能链路。

---

# 修复轮记录（2026-12-05 晚，head 76b6f029e）

- P1-3（凭据保存丢键）已由同事提交 `58553e9a7`（fix #5509 write path repo context）修复——
  其提交说明直接引用本扫描的 C1-C4 断链。本地复跑：C1-C4 全绿。
- 本轮 4 个 commit：
  - `30742dd51` P0-1/P1-2/P1-4：深链回补（defineProps+openInitialPlugin，78f1278ed 合并丢档）；
    凭据/参数/安装改读 A1 `plugin_json`；三处 scope 缺省 → repo。
  - `0fc1324c9` P2-6：zh/en「来源仓库/来源 commit」词条改口（后端强制必填）。
  - `dd8df3173` 棘轮同步：plugins.js ?v=72 / all-views.css ?v=170 / locale 四页 cacheVer
    + LOCALE_FINGERPRINT / D1 冻结 119→120。
  - `76b6f029e` openapi 副本 regen（78f1278ed 后累计漂移 103 行，含 58553e9a7 未同步的 repo 参数）。
- 修复后状态：功能脚本 41/41（`plugin_market_functional_run.log`）；插件域 pytest 226 绿；
  ratchet×4 + openapi 白名单 + i18n keys/usage + css-vars + 前端语法 + make lint 全绿；
  实构建产物核验：`initialPluginName`×3 / `deeplink_not_found`×1 / `plugin_json`×5。
- 未修（记录在案）：P2-5 自由行凭据链路（PUT /settings/credentials {provider,config} 为静默
  no-op + 引擎排除 plugin:* 上行 env）——需后端迁移，页面 toast 已半诚实声明。
- 教训（流程）：① merge 冲突解决丢代码 + 构建器对悬空标识符不告警 + 棘轮只看内容指纹
  → 唯一可靠防线是「按页面请求形状打后端的功能实测」+ 构建产物符号核验；
  ② eslint no-undef 未启用，可考虑纳入门禁。

