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
ok(/id="repoPickerPanel"[\s\S]*id="repoProviderChips"[\s\S]*id="repoSearch"[\s\S]*id="repoPickerList"/.test(html),
   'T1 弹层结构：来源标签 → 搜索 → 列表');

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
// 导出表是对象字面量，顺序会随新增入口变动；这里只校验每个入口都在导出表里。
const expStart = appSrc.indexOf('return {nav');
const expEnd = appSrc.indexOf('};', expStart);
const exportKeys = appSrc.slice(expStart, expEnd).split(',')
  .map((s) => s.split(':')[0].trim());
['toggleRepoPicker', 'closeRepoPicker', 'pickSidebarRepo', 'toggleRepoProvider',
  'clearRepoProviders', 'clearSidebarRepoSearch'].forEach((n) => {
  ok(exportKeys.indexOf(n) >= 0, 'T4 app 导出 ' + n);
});
ok(/function _resetSidebarRepoSearch[\s\S]*_sidebarProviders = \[\];/.test(appSrc),
   'T4 切换仓库时同时重置搜索与来源筛选');

// T5 样式对齐「选择引擎」弹层
ok(/\.sb-repopanel\{[\s\S]*border-radius:18px/.test(html), 'T5 弹层圆角');
ok(/\.sb-repochip\{[\s\S]*border-radius:999px/.test(html), 'T5 来源药丸标签');
ok(/var icon = _repoIconOfValue\(v, \d+\)/.test(appSrc), 'T5 平台由每行图标标识，无分组标题');
ok(/\.sb-repoopt-row\.is-selected\{background:var\(--rp-sel\)/.test(html), 'T5 当前项高亮落在整行');
ok(/sb-repofoot-item" onclick="app\.pickSidebarRepo\('__add__'\)"/.test(html),
   'T5 新增仓库入口固定在页脚');

// T6 触发器文案以 currentRepo 为准：筛选重建 select（无 selected 项）时不得回写成占位/别的仓
function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, `T6 找不到函数 ${name}`);
  const open = src.indexOf('{', start);
  let depth = 0;
  for (let i = open; i < src.length; i += 1) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('unbalanced braces: ' + name);
}
const triggerSrc = extractFn(appSrc, '_syncRepoPickerTrigger');
function runTrigger(selOptions, selectedIndex, cur, placeholder) {
  const label = {
    textContent: '',
    title: '',
    removeAttribute() {},
    setAttribute() {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      has(c) { return this._s.has(c); },
    },
  };
  const sel = { options: selOptions, selectedIndex };
  const $ = (id) => (id === 'repoSelect' ? sel : (id === 'repoPickerLabel' ? label : null));
  const currentRepo = () => cur;
  const stripRepoPrefix = (v) => String(v || '').replace(/^[a-z0-9_-]+:/i, '');
  const I18N = { t: () => placeholder || '选择仓库...' };
  // 触发器还要读作用域守卫与平台图标；本用例只验证文案，两者用恒真/空图标桩。
  const _repoInScope = () => true;
  const _repoIconOfValue = () => '';
  const _REPO_SWAP_ICON = '';
  const fn = new Function('$', 'currentRepo', 'stripRepoPrefix', 'I18N',
    '_repoInScope', '_repoIconOfValue', '_REPO_SWAP_ICON',
    triggerSrc + '\nreturn _syncRepoPickerTrigger;')(
    $, currentRepo, stripRepoPrefix, I18N, _repoInScope, _repoIconOfValue, _REPO_SWAP_ICON);
  fn();
  return label;
}
const curRepo = { fullName: 'acme/alpha', repoKey: 'gitcode:acme/alpha' };
// 筛选后 select 只剩占位项：文案仍必须是当前仓库名，而不是「选择仓库...」
let lb = runTrigger([{ value: '', textContent: '选择仓库...' }], 0, curRepo);
ok(lb.textContent === 'acme/alpha', 'T6 筛选无匹配时触发器仍显示当前仓库');
ok(!lb.classList.has('is-placeholder'), 'T6 筛选无匹配时不再落回占位样式');
// 命中项存在时优先用选项文案（保留 ★/组织标签）
lb = runTrigger([{ value: 'gitcode:acme/alpha', textContent: '★ acme/alpha' }], 0, curRepo);
ok(lb.textContent === '★ acme/alpha', 'T6 命中选项时沿用选项文案');
// 无当前仓库时保持占位
lb = runTrigger([{ value: '', textContent: '选择仓库...' }], 0, null);
ok(lb.textContent === '选择仓库...' && lb.classList.has('is-placeholder'),
   'T6 无当前仓库时保持占位');

// T7 选中项定位必须同步刷新弹层高亮（否则重开弹层仍高亮上一个仓库）
const selectFn = extractFn(appSrc, '_selectRepoOption');
ok(selectFn.includes('_renderRepoPickerList(sel)'), 'T7 选中后重绘弹层列表（当前项高亮同步）');
ok((selectFn.match(/_renderRepoPickerList\(sel\)/g) || []).length >= 3,
   'T7 三条命中分支 + 兜底都重绘列表');

// T8 无障碍/悬浮文案走 i18n（架构守护 D1）：title/aria-label 不得硬编码中文
ok(/id="repoPickerBtn"[^>]*data-i18n-title="app\.repo\.select"/.test(html),
   'T8 触发器 title 走 data-i18n-title');
ok(/id="repoPickerPanel"[^>]*data-i18n-title="app\.repo\.select"/.test(html),
   'T8 弹层 aria-label 走 data-i18n-title');
ok(/id="repoSearchClear"[^>]*data-i18n-title="app\.repo\.search_clear"/.test(html),
   'T8 清除搜索按钮走 data-i18n-title');
const zh = JSON.parse(fs.readFileSync(path.join(SHELL, 'locales/zh/app.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(SHELL, 'locales/en/app.json'), 'utf8'));
ok(!!(zh.repo && zh.repo.search_clear) && !!(en.repo && en.repo.search_clear),
   'T8 清除搜索词条 zh/en 双份存在');

// T9 弹层尺寸单一来源（架构守护 B2/C1）：CSS 变量是唯一出处，JS 不再写第二套数值
ok(/--rp-max-h:460px/.test(html) && (html.match(/--rp-max-h:460px/g) || []).length === 1,
   'T9 弹层高度上限只在 CSS 变量定义一次');
ok(/\.sb-repopanel\{[^}]*max-height:var\(--rp-max-h\)/.test(html),
   'T9 .sb-repopanel 的 max-height 引用同一变量');
ok(!/max-height:70vh/.test(html), 'T9 不再保留 70vh 第二套口径');
ok(/--rp-min-w/.test(appSrc) && /--rp-max-h/.test(appSrc) && /--rp-edge/.test(appSrc) && /--rp-gap/.test(appSrc),
   'T9 JS 从 CSS 变量读取弹层尺寸');
ok(!/Math\.min\(420/.test(appSrc) && !/Math\.max\(r\.width, 300\)/.test(appSrc),
   'T9 JS 不再硬编码 420/300');

// T10 弹层语义与键盘闭环（架构守护 I3）：dialog + Esc + chips 多选语义
ok(/id="repoPickerPanel"[^>]*role="dialog"/.test(html), 'T10 弹层用 role=dialog');
ok(/id="repoPickerBtn"[^>]*aria-haspopup="dialog"/.test(html), 'T10 触发器 aria-haspopup=dialog');
ok(/function _onRepoPickerKey[\s\S]*?Escape[\s\S]*?closeRepoPicker\(\)/.test(appSrc),
   'T10 Esc 关闭弹层');
ok(/addEventListener\('keydown', _onRepoPickerKey/.test(appSrc) &&
   /removeEventListener\('keydown', _onRepoPickerKey/.test(appSrc),
   'T10 keydown 监听成对增删');
ok(/aria-pressed="' \+ \(on \? 'true' : 'false'\)/.test(appSrc),
   'T10 来源 chips 带 aria-pressed 多选语义');

// T11 强调底反白字走主题令牌（I1）
ok(/\.sb-repochip\.on\{[^}]*color:var\(--c\)/.test(html),
   'T11 chips 选中态反白字走 --c');

// T12 触发器文案的国际化：标签不挂 data-i18n（避免 i18n 回写），占位文案由 I18N.t 生成，
//     语言切换由 grape:langchange 回调重算（而非等下次开弹层）。
ok(!/id="repoPickerLabel"[^>]*data-i18n=/.test(html), 'T12 标签不挂 data-i18n');
ok(appSrc.includes("addEventListener('grape:langchange'"), 'T12 监听 grape:langchange');
const zhSelect = zh.repo && zh.repo.select;
const enSelect = en.repo && en.repo.select;
ok(zhSelect === '选择仓库...' && enSelect === 'Select repository...', 'T12 占位词条 zh/en 双份');
lb = runTrigger([{ value: '', textContent: '选择仓库...' }], 0, null, enSelect);
ok(lb.textContent === enSelect && lb.classList.has('is-placeholder'),
   'T12 英文占位由 I18N.t 生成');
lb = runTrigger([{ value: '', textContent: '选择仓库...' }], 0, curRepo, enSelect);
ok(lb.textContent === 'acme/alpha', 'T12 有当前仓库时语言切换不回退占位');

// T13 语言切换只重绘文案，不触发空列表自愈（避免清 currentRepo / 补拉）
ok(/function _paintSidebarRepoOptions\(skipSelfHeal\)/.test(appSrc),
   'T13 重绘支持 skipSelfHeal 开关');
ok(/if \(_realOpts === 0 && !skipSelfHeal\)/.test(appSrc),
   'T13 自愈分支识别 skipSelfHeal');
ok(/_realOpts === 0[\s\S]*?\(_sidebarProviders && _sidebarProviders\.length\)/.test(appSrc),
   'T13 来源筛选筛空不触发自愈');
ok(/_paintSidebarRepoOptions\(true\)/.test(appSrc),
   'T13 langchange 重绘传 skipSelfHeal=true');

console.log(`PASS tests/js/test_issue_5269_workspace_repo_filter.js (${count} assertions)`);