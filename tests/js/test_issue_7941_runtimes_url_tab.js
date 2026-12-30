/*
 * Issue #7941 — Engines / Workers tab 与 URL 双向同步回归
 *
 * 验：
 *   1) 纯函数 parse/normalize/build/resolve/entry：缺省/非法回退 engines，workers 可往返；
 *   2) history 调用构造/执行：push/replace 分派、state 携带 view/param 并保留旧 state、
 *      hash 随 tab 规范化，history 缺失/无方法时不抛错；
 *   3) Vue 组件实际逻辑（stub 依赖执行）：切换 push 历史并选 loader，初载 replace 规范化；
 *   4) entry 实际逻辑（stub 依赖执行）：从 location.hash 解析 tab 并作为 initialTab 传入组件。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '../..');
const MODULE = path.join(REPO, 'src/api/frontend/app/src/views/runtime-tab-url.js');
const VIEW = path.join(REPO, 'src/api/frontend/app/src/views/RuntimesView.vue');
const ENTRY = path.join(REPO, 'src/api/frontend/app/src/views/entries/runtimes-view.js');

function loadModule() {
  const src = fs.readFileSync(MODULE, 'utf8').replace(/^export /gm, '');
  return new Function(
    src +
      '\nreturn { RUNTIMES_TABS, RUNTIMES_TAB_DEFAULT, normalizeRuntimesTab, parseRuntimesTabHash, buildRuntimesTabHash, resolveRuntimesInitialTab, buildRuntimesTabHistoryCall, applyRuntimesTabHistory, resolveRuntimesEntryProps };'
  )();
}

const M = loadModule();
const vue = fs.readFileSync(VIEW, 'utf8');
const entrySrc = fs.readFileSync(ENTRY, 'utf8');

// 按大括号配对从 .vue 源中取出一个具名函数（用于真实执行组件逻辑，而非文本匹配）
function fnBody(name) {
  const i = vue.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 function ' + name);
  let d = 0, started = false;
  for (let j = i; j < vue.length; j++) {
    if (vue[j] === '{') { d++; started = true; }
    else if (vue[j] === '}') {
      d--;
      if (started && d === 0) return vue.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

function blockFrom(marker) {
  const i = vue.indexOf(marker);
  if (i < 0) throw new Error('未找到 ' + marker);
  const open = vue.indexOf('{', i);
  let d = 0;
  for (let j = open; j < vue.length; j++) {
    if (vue[j] === '{') d++;
    else if (vue[j] === '}') {
      d--;
      if (d === 0) return vue.slice(open, j + 1);
    }
  }
  throw new Error(marker + ' 括号不闭合');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('parseRuntimesTabHash 识别 engines / workers，其余返回空', function () {
  assert.strictEqual(M.parseRuntimesTabHash('#runtimes/engines'), 'engines');
  assert.strictEqual(M.parseRuntimesTabHash('#runtimes/workers'), 'workers');
  assert.strictEqual(M.parseRuntimesTabHash('#runtimes/workers?x=1'), 'workers');
  assert.strictEqual(M.parseRuntimesTabHash('#runtimes'), '');
  assert.strictEqual(M.parseRuntimesTabHash('#runtimes/unknown'), '');
  assert.strictEqual(M.parseRuntimesTabHash('#tasks/1'), '');
  assert.strictEqual(M.parseRuntimesTabHash(''), '');
});

check('normalizeRuntimesTab 缺省/非法回退 engines', function () {
  assert.strictEqual(M.normalizeRuntimesTab(''), 'engines');
  assert.strictEqual(M.normalizeRuntimesTab(null), 'engines');
  assert.strictEqual(M.normalizeRuntimesTab('bogus'), 'engines');
  assert.strictEqual(M.normalizeRuntimesTab('WORKERS'), 'workers');
});

check('buildRuntimesTabHash 产出两个可区分 URL', function () {
  assert.strictEqual(M.buildRuntimesTabHash('engines'), '#runtimes/engines');
  assert.strictEqual(M.buildRuntimesTabHash('workers'), '#runtimes/workers');
  assert.strictEqual(M.buildRuntimesTabHash('bogus'), '#runtimes/engines');
  assert.notStrictEqual(M.buildRuntimesTabHash('engines'), M.buildRuntimesTabHash('workers'));
});

check('resolveRuntimesInitialTab：显式 initialTab 优先，否则回退 hash，默认 engines', function () {
  assert.strictEqual(M.resolveRuntimesInitialTab('', '#runtimes/workers'), 'workers');
  assert.strictEqual(M.resolveRuntimesInitialTab('engines', '#runtimes/workers'), 'engines');
  assert.strictEqual(M.resolveRuntimesInitialTab('WORKERS', '#runtimes/engines'), 'workers');
  assert.strictEqual(M.resolveRuntimesInitialTab('', '#tasks/1'), 'engines');
  assert.strictEqual(M.resolveRuntimesInitialTab(null, ''), 'engines');
});

check('buildRuntimesTabHistoryCall：push/replace 分派、state 携带 view/param、保留旧 state', function () {
  const push = M.buildRuntimesTabHistoryCall('workers', 'push', { foo: 1 });
  assert.strictEqual(push.method, 'pushState');
  assert.deepStrictEqual(push.state, { foo: 1, view: 'runtimes', param: 'workers' });
  assert.strictEqual(push.hash, '#runtimes/workers');

  const rep = M.buildRuntimesTabHistoryCall('bogus', 'replace', null);
  assert.strictEqual(rep.method, 'replaceState');
  assert.deepStrictEqual(rep.state, { view: 'runtimes', param: 'engines' });
  assert.strictEqual(rep.hash, '#runtimes/engines');
});

check('applyRuntimesTabHistory：按方法名调用 history 并传 state/title/hash', function () {
  const calls = [];
  const hist = {
    state: { keep: 'x' },
    pushState: function (st, title, hash) { calls.push(['pushState', st, title, hash]); },
    replaceState: function (st, title, hash) { calls.push(['replaceState', st, title, hash]); },
  };
  const p = M.applyRuntimesTabHistory(hist, 'workers', 'push');
  assert.strictEqual(p.method, 'pushState');
  assert.strictEqual(calls.length, 1);
  assert.deepStrictEqual(calls[0], [
    'pushState', { keep: 'x', view: 'runtimes', param: 'workers' }, '', '#runtimes/workers',
  ]);

  const r = M.applyRuntimesTabHistory(hist, 'engines', 'replace');
  assert.strictEqual(r.method, 'replaceState');
  assert.deepStrictEqual(calls[1], [
    'replaceState', { keep: 'x', view: 'runtimes', param: 'engines' }, '', '#runtimes/engines',
  ]);

  assert.strictEqual(M.applyRuntimesTabHistory(null, 'workers', 'push'), null);
  assert.strictEqual(M.applyRuntimesTabHistory({}, 'workers', 'replace'), null);
});

check('resolveRuntimesEntryProps：调用方 tab 优先，否则从 hash 解析', function () {
  assert.deepStrictEqual(M.resolveRuntimesEntryProps('engines', '#runtimes/workers'),
    { initialTab: 'engines' });
  assert.deepStrictEqual(M.resolveRuntimesEntryProps(undefined, '#runtimes/workers'),
    { initialTab: 'workers' });
  assert.deepStrictEqual(M.resolveRuntimesEntryProps('', ''), { initialTab: '' });
});

check('Vue switchTab 实际逻辑：更新 tab、push 历史、按 tab 选 loader', function () {
  const histCalls = [];
  const G = { window: { history: {
    state: {},
    pushState: function (st, title, hash) { histCalls.push(['pushState', st, hash]); },
    replaceState: function () { histCalls.push(['replaceState']); },
  } } };
  const syncTabUrl = new Function('G', 'applyRuntimesTabHistory',
    fnBody('syncTabUrl') + '\nreturn syncTabUrl;')(G, M.applyRuntimesTabHistory);
  const loaders = { devices: 0, runtimes: 0 };
  const tab = { value: 'engines' };
  const sceneDropdown = { value: true };
  const tagDropdown = { value: true };
  const switchTab = new Function('tab', 'syncTabUrl', 'sceneDropdown', 'tagDropdown',
    'loadRuntimeDevices', 'loadRuntimesData',
    fnBody('switchTab') + '\nreturn switchTab;')(
    tab, syncTabUrl, sceneDropdown, tagDropdown,
    function () { loaders.devices++; }, function () { loaders.runtimes++; });

  switchTab('workers');
  assert.strictEqual(tab.value, 'workers');
  assert.strictEqual(sceneDropdown.value, false);
  assert.strictEqual(tagDropdown.value, false);
  assert.strictEqual(loaders.devices, 1);
  assert.strictEqual(loaders.runtimes, 0);
  assert.deepStrictEqual(histCalls, [
    ['pushState', { view: 'runtimes', param: 'workers' }, '#runtimes/workers'],
  ]);

  switchTab('workers');
  assert.strictEqual(loaders.devices, 1, '同 tab 再切不重复加载/写历史');
  assert.strictEqual(histCalls.length, 1);

  switchTab('engines');
  assert.strictEqual(tab.value, 'engines');
  assert.strictEqual(loaders.runtimes, 1);
  assert.deepStrictEqual(histCalls[1], [
    'pushState', { view: 'runtimes', param: 'engines' }, '#runtimes/engines',
  ]);
});

check('Vue onMounted 实际逻辑：初载 replaceState 规范化 URL 并按 tab 选 loader', function () {
  const histCalls = [];
  const listeners = [];
  const G = {
    window: {
      history: {
        state: {},
        pushState: function () { histCalls.push(['pushState']); },
        replaceState: function (st, title, hash) { histCalls.push(['replaceState', st, hash]); },
      },
      addEventListener: function () {},
    },
    localStorage: { getItem: function () { return '{"username":"u"}'; } },
  };
  const syncTabUrl = new Function('G', 'applyRuntimesTabHistory',
    fnBody('syncTabUrl') + '\nreturn syncTabUrl;')(G, M.applyRuntimesTabHistory);
  const loaders = { devices: 0, runtimes: 0, meta: 0, repo: 0, scenes: 0 };
  const body = blockFrom('onMounted(function ()');
  const mountHook = new Function(
    'G', 'document', 'grapeUsername', 'syncTabUrl', 'tab',
    'loadEngineMeta', 'loadRuntimeDevices', 'loadRuntimesData',
    'loadRepoAvailability', 'ensureSceneTags', 'onDocClick', 'onPluginConfigSaved',
    'return function () ' + body + ';')(
    G, { addEventListener: function (n) { listeners.push(n); } }, '',
    syncTabUrl, { value: 'workers' },
    function () { loaders.meta++; }, function () { loaders.devices++; },
    function () { loaders.runtimes++; }, function () { loaders.repo++; },
    function () { loaders.scenes++; }, function () {}, function () {});

  mountHook();
  assert.deepStrictEqual(histCalls, [
    ['replaceState', { view: 'runtimes', param: 'workers' }, '#runtimes/workers'],
  ]);
  assert.strictEqual(loaders.devices, 1, 'workers 初载应走 devices loader');
  assert.strictEqual(loaders.runtimes, 0);
  assert.strictEqual(loaders.meta, 1);
  assert.strictEqual(loaders.repo, 1);
  assert.strictEqual(loaders.scenes, 1);
  assert.deepStrictEqual(listeners, ['click']);
});

check('entry 实际逻辑：renderRuntimes 从 hash 解析 initialTab 传入组件', function () {
  const src = entrySrc.replace(/^import .*$/gm, '');
  const mounts = [];
  const createApp = function (comp, props) {
    return { mount: function () { mounts.push(props); }, unmount: function () {} };
  };
  const stubWin = { location: { hash: '#runtimes/workers' } };
  const stubDoc = {
    getElementById: function () { return { innerHTML: '' }; },
    createElement: function () { return {}; },
    head: { appendChild: function () {} },
  };
  const RuntimesView = { name: 'RuntimesView' };
  new Function('createApp', 'RuntimesView', 'resolveRuntimesEntryProps', 'document', 'window',
    src + '\nreturn window.renderRuntimes;')(
    createApp, RuntimesView, M.resolveRuntimesEntryProps, stubDoc, stubWin);
  assert.strictEqual(typeof stubWin.renderRuntimes, 'function');

  stubWin.renderRuntimes(undefined);
  assert.deepStrictEqual(mounts[0], { initialTab: 'workers' });

  stubWin.renderRuntimes('engines');
  assert.deepStrictEqual(mounts[1], { initialTab: 'engines' });

  stubWin.location.hash = '#tasks/1';
  stubWin.renderRuntimes(undefined);
  assert.deepStrictEqual(mounts[2], { initialTab: '' });
});

console.log('\n#7941 全部通过 (' + passed + '/10)');