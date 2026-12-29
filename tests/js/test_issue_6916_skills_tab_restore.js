/*
 * Issue #6916 回归测试：标签页失焦恢复不得重置技能页
 *
 * 运行：node tests/js/test_issue_6916_skills_tab_restore.js
 *
 * 验证点：
 *   1. 技能视图（skills:<tab>）隐藏超过阈值后切回不触发 app.nav 重挂载——
 *      nav 只接受一级视图名，nav('skills') 会重建 SkillsView 并丢弃页签与草稿
 *   2. 非技能视图仍按原节奏重渲染（数据新鲜度不回退）
 *   3. 带二级标识的非技能视图（scene-market:official / plugins:<tab>）仍 nav 一级视图名，
 *      否则 nav 无匹配分支会停在加载态
 *   4. dashboard/chat 编辑态保护仍有效
 *   5. SkillsView 草稿快照/保存/回填与 watcher 的实际行为（整页刷新后文件名字段仍在）
 */

const assert = require('assert');
const path = require('path');
const fs = require('fs');

function makeDom() {
  const elements = {};
  const ids = ['loginView','sidebar','mainView','tb','pageTitle','repoSelect','pageContent','repoTitle','welcomeUser','userName','userAvatar','userRole','loginLinks','pwdLogin','gitBtn','loginUser','loginPass','helpOverlay','helpDrawer','gotoReposOverlay','nav-dash'];
  for (const id of ids) {
    elements[id] = {
      _id: id,
      classList: { _set:new Set(), add(c){this._set.add(c);}, remove(c){this._set.delete(c);}, toggle(c,f){ if(f===undefined) f=!this._set.has(c); f?this._set.add(c):this._set.delete(c);}, contains(c){return this._set.has(c);} },
      style: {},
      innerHTML: '',
      textContent: '',
      value: '',
      options: [],
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      nextElementSibling: null,
      closest: () => null,
    };
  }
  const listeners = {};
  const dom = {
    visibilityState: 'visible',
    getElementById(id) { return elements[id] || null; },
    querySelector: () => null,
    querySelectorAll: () => { const a = []; a.forEach = Array.prototype.forEach; return a; },
    createElement: () => ({ style:{}, classList:elements['loginView'].classList, textContent:'', innerHTML:'', appendChild:()=>{}, remove(){}, querySelector:()=>null }),
    body: { appendChild: () => {} },
    documentElement: { setAttribute(){}, removeAttribute(){} },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  };
  const store = {};
  const localStorage = {
    getItem(k) { return store[k] ?? null; },
    setItem(k,v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; },
    clear() { for (const k of Object.keys(store)) delete store[k]; },
  };
  return { dom, elements, localStorage, listeners };
}

function makeSessionStore() {
  return {
    _s: {},
    getItem(k) { return (k in this._s) ? this._s[k] : null; },
    setItem(k,v) { this._s[k] = String(v); },
    removeItem(k) { delete this._s[k]; },
    clear() { this._s = {}; },
  };
}

const appJsPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
const src = fs.readFileSync(appJsPath, 'utf8');
const RealDate = Date;

function loadApp(dom, localStorage, sessionStore, clock) {
  var navLog = [];
  var timers = [];
  var win = {
    _currentView: '',
    _currentParam: null,
    innerWidth: 1280,
    history: {
      _state: null,
      pushState(s, t, u){ this._state = s; },
      replaceState(s, t, u){ this._state = s; },
      get state() { return this._state; },
    },
    location: { hash: '', search: '', pathname: '/' },
    addEventListener(){},
    dispatchEvent(){ return true; },
    CustomEvent: function(){},
  };
  var API = { get: () => Promise.resolve({ repos: [] }), post: () => Promise.resolve({}), scheduleProactiveRefresh: () => {} };
  var I18N = { t: (k) => k, getLang: () => 'zh', isLangLoaded: () => true };
  function FakeDate(...args) {
    if (args.length) return new RealDate(...args);
    return new RealDate(clock.t);
  }
  FakeDate.now = () => clock.t;
  FakeDate.parse = RealDate.parse;
  FakeDate.UTC = RealDate.UTC;
  var sandbox = {
    document: dom,
    fmtLocalTime: function (v) { return v ? String(v) : '-'; },
    fmtTimestamp8: function (v) { return v ? String(v) : '-'; },
    window: win,
    localStorage,
    sessionStorage: sessionStore,
    API,
    I18N,
    console: { log(){}, error(){}, warn(){} },
    fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
    setTimeout(fn) { timers.push(fn); return timers.length; },
    clearTimeout() {},
    setInterval() { return 0; },
    clearInterval() {},
    Date: FakeDate,
    JSON, Array, Object, String, Number, Boolean, Math,
    encodeURIComponent, decodeURIComponent, URLSearchParams,
    CustomEvent: function(){},
    AbortController: function(){ this.abort = () => {}; this.signal = {}; },
    renderSceneDetailLocal(){}, renderSceneDetail(){}, renderSceneMarket(){},
    renderAutopilot(){}, renderAutopilotDetail(){}, renderSkillDetail(){},
  };
  var keys = Object.keys(sandbox);
  var vals = keys.map(k => sandbox[k]);
  var fn = new Function(...keys, src + '\n; return (typeof app !== "undefined") ? app : null;');
  var app = fn(...vals);
  if (app && app.nav) {
    var origNav = app.nav;
    app.nav = function(view, param) {
      navLog.push({ view: view, param: param });
      return origNav.call(this, view, param);
    };
  }
  return { app, window: win, navLog, timers };
}

function fireVisibility(dom, listeners, state, clock, deltaMs) {
  dom.visibilityState = state;
  if (state === 'hidden') {
    clock.t += deltaMs || 0;
  } else {
    clock.t += deltaMs || 0;
  }
  (listeners['visibilitychange'] || []).forEach(fn => fn());
}

function runTimers(harness) {
  var pending = harness.timers.splice(0, harness.timers.length);
  pending.forEach(fn => fn());
}

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; console.log('  \u2713 ' + name); }
  catch (e) { failed++; console.log('  \u2717 ' + name + '\n    ' + e.message); }
}

console.log('Issue #6916: 标签页失焦恢复保留技能页签与草稿 — 回归测试\n');

function setup() {
  const { dom, localStorage, listeners } = makeDom();
  const sessionStore = makeSessionStore();
  const clock = { t: 1000000 };
  // 先隐藏，再前进 61s 后切回：命中 >60s 阈值
  const harness = loadApp(dom, localStorage, sessionStore, clock);
  return { dom, listeners, clock, harness };
}

test('skills:<tab> 切回不触发 nav 重挂载（页签与草稿保留）', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'skills:user';
  harness.window._currentParam = null;
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  runTimers(harness);
  assert.deepStrictEqual(harness.navLog, [],
    '技能视图切回不应 nav 重挂载，实际调用: ' + JSON.stringify(harness.navLog));
});

test('skills 一级视图同样不重挂载', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'skills';
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  runTimers(harness);
  assert.deepStrictEqual(harness.navLog, []);
});

test('非技能视图仍按原节奏重渲染', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'dash';
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  // nav 包装先记账再执行；精简 DOM mock 在完整渲染中缺 API，只断言「发起了重渲染」
  try { runTimers(harness); } catch (e) {}
  assert.strictEqual(harness.navLog.length, 1, 'dash 应重渲染一次');
  assert.strictEqual(harness.navLog[0].view, 'dash');
});

test('隐藏时间未超阈值不重渲染', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'dash';
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 30000);
  runTimers(harness);
  assert.deepStrictEqual(harness.navLog, []);
});

test('dashboard 编辑态保护仍有效', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'dash';
  harness.window._dashboardEditing = true;
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  runTimers(harness);
  assert.deepStrictEqual(harness.navLog, []);
});

test('场景市场二级标识 scene-market:official 仍 nav 一级视图名', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'scene-market:official';
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  try { runTimers(harness); } catch (e) {}
  assert.strictEqual(harness.navLog.length, 1, 'scene-market:official 应重渲染一次');
  assert.strictEqual(harness.navLog[0].view, 'scene-market',
    'nav 目标必须是已注册的一级视图名，实际: ' + JSON.stringify(harness.navLog));
});

test('插件市场二级标识 plugins:detail 仍 nav 一级视图名', () => {
  const { dom, listeners, clock, harness } = setup();
  harness.window._currentView = 'plugins:detail';
  fireVisibility(dom, listeners, 'hidden', clock, 0);
  fireVisibility(dom, listeners, 'visible', clock, 61000);
  try { runTimers(harness); } catch (e) {}
  assert.strictEqual(harness.navLog.length, 1, 'plugins:detail 应重渲染一次');
  assert.strictEqual(harness.navLog[0].view, 'plugins',
    'nav 目标必须是已注册的一级视图名，实际: ' + JSON.stringify(harness.navLog));
});

// ── SkillsView 草稿保留：抽出真实函数在沙箱执行 ──
const skillsSrc = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/SkillsView.vue'),
  'utf8'
);
const DRAFT_SAVE_TAIL = 'watch(uploadFileMeta, _draftSave, { deep: true })';
const DRAFT_PREFIX = 'grape.skillsView.draft:';

function draftSource() {
  const start = skillsSrc.indexOf('// ── 草稿保留');
  const end = skillsSrc.indexOf(DRAFT_SAVE_TAIL);
  assert.ok(start >= 0 && end > start, 'SkillsView 缺少草稿保留区块');
  return skillsSrc.slice(start, end + DRAFT_SAVE_TAIL.length);
}

function makeDraftHarness(winDraft) {
  const store = makeSessionStore();
  const win = { sessionStorage: store };
  if (winDraft) win.__grapeSkillsDraft = winDraft;
  const G = { window: win, app: { currentRepo: () => ({ fullName: 'o/r' }) } };
  let dirty = false;
  const watchers = [];
  function mkRef(v) {
    const r = { _v: v };
    Object.defineProperty(r, 'value', {
      get() { return r._v; },
      set(n) { r._v = n; dirty = true; },
    });
    return r;
  }
  function reactive(o) {
    return new Proxy(o, {
      set(t, k, v) { t[k] = v; dirty = true; return true; },
      deleteProperty(t, k) { delete t[k]; dirty = true; return true; },
    });
  }
  function watch(src, cb, opts) { watchers.push({ src, cb, opts }); }
  function computed(fn) { return { get value() { return fn(); } }; }
  const tab = mkRef('official');
  const uploadStage = mkRef('idle');
  const showUpload = mkRef(false);
  const uploadedId = mkRef(0);
  const stageLocked = { value: false };
  const uploadForm = reactive({ agentType: '', displayName: '', file: null, aiAnalyze: true });
  const uploadFileMeta = reactive({ name: '', sizeText: '' });
  const uploadSelected = { get value() { return !!(uploadForm.file || uploadFileMeta.name); } };
  const fns = new Function(
    'G', 'tab', 'uploadStage', 'showUpload', 'uploadedId', 'stageLocked', 'uploadForm',
    'uploadFileMeta', 'uploadSelected', 'watch', 'computed', 'JSON',
    draftSource() +
      '\nreturn { snapshot: _draftSnapshot, save: _draftSave, restore: _draftRestore, clear: _draftClear };'
  )(G, tab, uploadStage, showUpload, uploadedId, stageLocked, uploadForm, uploadFileMeta,
    uploadSelected, watch, computed, JSON);
  return Object.assign({}, fns, {
    tab, uploadStage, showUpload, uploadedId, uploadForm, uploadFileMeta, uploadSelected,
    store, win,
    watchCount: watchers.length,
    flush() { if (!dirty) return; dirty = false; watchers.forEach((w) => w.cb()); },
  });
}

test('草稿回填后 watcher 保存：只选文件未填名称不被擦除', () => {
  const h = makeDraftHarness();
  h.store.setItem(DRAFT_PREFIX + 'o/r', JSON.stringify({
    tab: 'user',
    upload: { displayName: '', agentType: '', aiAnalyze: true, stage: 'ready', uploadedId: 0, fileName: 'pkg.zip', fileSizeText: '1.0 KB' },
  }));
  h.restore();
  h.flush();
  assert.strictEqual(h.tab.value, 'user');
  assert.strictEqual(h.uploadFileMeta.name, 'pkg.zip');
  assert.strictEqual(h.uploadForm.file, null, '整页刷新后 File 不可还原');
  const saved = JSON.parse(h.store.getItem(DRAFT_PREFIX + 'o/r'));
  assert.ok(saved && saved.upload, '空 touched 判定把非空草稿覆盖为空');
  assert.strictEqual(saved.upload.fileName, 'pkg.zip');
});

test('草稿回填：已回填的文件名让文件卡与名称/Agent 字段可见', () => {
  const h = makeDraftHarness();
  h.store.setItem(DRAFT_PREFIX + 'o/r', JSON.stringify({
    tab: 'repo',
    upload: { displayName: '演示技能', agentType: 'qa', aiAnalyze: true, stage: 'ready', uploadedId: 0, fileName: 'pkg.zip', fileSizeText: '1.0 KB' },
  }));
  h.restore();
  assert.strictEqual(h.uploadSelected.value, true, '文件名在场应视为已选上传包');
  assert.strictEqual(h.showUpload.value, true);
  assert.strictEqual(h.uploadForm.displayName, '演示技能');
  assert.strictEqual(h.uploadForm.agentType, 'qa');
});

test('编辑器：文件卡与字段依据 uploadSelected 显示，而非仅 uploadForm.file', () => {
  assert.match(skillsSrc, /v-if="uploadSelected" class="up-file"/, '文件卡仍只看 uploadForm.file');
  assert.match(skillsSrc, /v-if="uploadSelected && uploadStage !== 'done'"/, '名称/Agent 字段仍只看 uploadForm.file');
  assert.match(skillsSrc, /const uploadSelected = computed\(function \(\) \{\s*return !!\(uploadForm\.file \|\| uploadFileMeta\.name\)/,
    'uploadSelected 未把恢复的文件名计入');
});

test('草稿快照：done 只保留页签、不保存上传态', () => {
  const h = makeDraftHarness();
  h.tab.value = 'repo';
  h.showUpload.value = true;
  h.uploadForm.displayName = '已完成';
  h.uploadStage.value = 'done';
  const snap = h.snapshot();
  assert.strictEqual(snap.upload, null, 'done 不应再作为未完成草稿保存');
  assert.strictEqual(snap.tab, 'repo');
});

test('草稿清理：内存与 sessionStorage 按仓库移除', () => {
  const h = makeDraftHarness({ 'o/r': { tab: 'user', upload: { fileName: 'a.zip' }, file: null } });
  h.store.setItem(DRAFT_PREFIX + 'o/r', JSON.stringify({ tab: 'user', upload: { fileName: 'a.zip' } }));
  h.clear();
  assert.strictEqual(h.win.__grapeSkillsDraft['o/r'], undefined, '内存草稿未移除');
  assert.strictEqual(h.store.getItem(DRAFT_PREFIX + 'o/r'), null, 'sessionStorage 草稿未移除');
});

test('草稿 watcher：页签与表单变化都会落盘', () => {
  const h = makeDraftHarness();
  assert.ok(h.watchCount >= 6, '草稿 watcher 未覆盖页签/弹窗/阶段/表单');
  h.tab.value = 'user';
  h.flush();
  assert.strictEqual(JSON.parse(h.store.getItem(DRAFT_PREFIX + 'o/r')).tab, 'user');
  h.showUpload.value = true;
  h.uploadForm.displayName = '技能名';
  h.flush();
  const saved = JSON.parse(h.store.getItem(DRAFT_PREFIX + 'o/r'));
  assert.ok(saved.upload, '表单变化未形成上传草稿');
  assert.strictEqual(saved.upload.displayName, '技能名');
});

test('空草稿只恢复页签，不重开上传弹窗', () => {
  const h = makeDraftHarness();
  h.store.setItem(DRAFT_PREFIX + 'o/r', JSON.stringify({ tab: 'user', upload: null }));
  h.restore();
  assert.strictEqual(h.tab.value, 'user');
  assert.strictEqual(h.showUpload.value, false);
});

console.log('\n' + passed + ' passed, ' + failed + ' failed');
if (failed) process.exit(1);