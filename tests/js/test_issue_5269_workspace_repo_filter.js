/*
 * Issue #5269 工作区仓库列表查询优化：源码/行为回归
 *
 * 运行：node tests/js/test_issue_5269_workspace_repo_filter.js
 *
 * 背景：侧边栏「仓库」下拉原先是「搜索框在 select 外面 + 原生 select 无法放筛选」。
 * 本次改为「选择引擎」同款弹层：搜索框内嵌到弹层、来源标签多选、平台分组列表；
 * 原生 #repoSelect 仅隐藏保留作状态/兼容存储（app.js 多处读 options）。
 *
 * 验证点：
 *   T1 #repoSelect 仍存在且被隐藏；搜索框 #repoSearch 位于 #repoPickerPanel 内
 *   T2 弹层含来源标签容器 #repoProviderChips，app.js 用 repo_key 前缀判定来源
 *   T3 来源筛选与搜索取交集（先 keyword 后 provider）
 *   T4 弹层渲染/选择/清除函数的接线完整（app 暴露）
 *   T5 样式类与「选择引擎」弹层同款（圆角/药丸/分组）
 */
const assert = require('assert');
const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP_JS = path.join(SHELL, 'js/app.js');
const INDEX = path.join(SHELL, 'index.html');

const html = fs.readFileSync(INDEX, 'utf8');
const appSrc = fs.readFileSync(APP_JS, 'utf8');
let count = 0;
const ok = (cond, msg) => {
  assert.ok(cond, msg);
  count += 1;
};

// T1 隐藏 select + 内嵌搜索框
ok(/<select[^>]*id="repoSelect"[^>]*class="sb-reposelect"/.test(html),
   'T1 原生 select 保留（隐藏兼容存储）');
ok(/\.sb-sel \.sb-reposelect\{[^}]*opacity:0/.test(html),
   'T1 原生 select 视觉隐藏');
const panelIdx = html.indexOf('id="repoPickerPanel"');
const searchIdx = html.indexOf('id="repoSearch"');
ok(panelIdx > 0 && searchIdx > panelIdx, 'T1 搜索框位于仓库弹层内部');
ok(/id="repoPickerBtn"/.test(html), 'T1 弹层触发器存在');
ok(/id="repoPickerPanel"[\s\S]*id="repoSearch"[\s\S]*id="repoProviderChips"[\s\S]*id="repoPickerList"/.test(html),
   'T1 弹层结构：搜索 → 来源标签 → 列表');

// T2 来源标签与 repo_key 前缀判定
ok(/id="repoProviderChips"/.test(html), 'T2 来源标签容器存在');
const provFnMatch = appSrc.match(/function _providerOfRepo\(r\) \{[\s\S]*?\n  \}/);
ok(!!provFnMatch, 'T2 _providerOfRepo 定义存在');
const providerOfRepo = new Function('return (' + provFnMatch[0] + ')')();
ok(providerOfRepo({ repo_key: 'github:o/r' }) === 'github', 'T2 github 前缀');
ok(providerOfRepo({ repo_key: 'gitee:o/r' }) === 'gitee', 'T2 gitee 前缀');
ok(providerOfRepo({ repo_key: 'gitcode:o/r' }) === 'gitcode', 'T2 gitcode 前缀');
ok(providerOfRepo({ repo_key: 'o/r', provider: 'gitlab' }) === 'gitlab', 'T2 无前缀回落 provider');
ok(providerOfRepo({ repo_key: 'o/r' }) === 'gitcode', 'T2 再回落 gitcode');

// T3 搜索 + 来源取交集
ok(/var repos = _sidebarReposAll\.filter\(function\(r\) \{ return _sidebarRepoMatch\(r, q\); \}\);[\s\S]*_sidebarProviders\.indexOf\(_providerOfRepo\(r\)\) >= 0/.test(appSrc),
   'T3 来源筛选在关键字过滤结果上取交集');

// T4 交互接线
ok(/function toggleRepoPicker\(/.test(appSrc), 'T4 toggleRepoPicker 定义');
ok(/function _renderRepoPickerList\(/.test(appSrc), 'T4 弹层列表渲染');
ok(/function pickSidebarRepo\(/.test(appSrc), 'T4 弹层选择复用 switchRepo');
ok(/function toggleRepoProvider\(/.test(appSrc), 'T4 来源多选切换');
ok(/function clearRepoProviders\(/.test(appSrc), 'T4 来源筛选清空');
ok(/function clearSidebarRepoSearch\(/.test(appSrc), 'T4 搜索清空');
ok(/toggleRepoPicker, closeRepoPicker, pickSidebarRepo, toggleRepoProvider, clearRepoProviders, clearSidebarRepoSearch/.test(appSrc),
   'T4 app 对象暴露全部交互入口');
ok(/function _resetSidebarRepoSearch[\s\S]*_sidebarProviders = \[\];/.test(appSrc),
   'T4 切换仓库时同时重置搜索与来源筛选');

// T5 样式对齐「选择引擎」弹层
ok(/\.sb-repopanel\{[\s\S]*border-radius:12px/.test(html), 'T5 弹层圆角');
ok(/\.sb-repochip\{[\s\S]*border-radius:999px/.test(html), 'T5 来源药丸标签');
ok(/\.sb-repogroup\{/.test(html), 'T5 平台分组标题');
ok(/\.sb-repoopt\.is-selected\{/.test(html), 'T5 当前项高亮');

console.log(`PASS tests/js/test_issue_5269_workspace_repo_filter.js (${count} assertions)`);