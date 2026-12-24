
const assert = require('assert');
const path = require('path');
const fs = require('fs');

function makeDom() {
  const store = {};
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
  const dom = {
    getElementById(id) { return elements[id] || null; },
    querySelector: () => null,
    querySelectorAll: () => { const a = []; a.forEach = Array.prototype.forEach; return a; },
    createElement: () => ({ style:{}, classList:elements['loginView'].classList, textContent:'', innerHTML:'', appendChild:()=>{}, remove(){}, querySelector:()=>null }),
    body: { appendChild: () => {} },
    documentElement: { setAttribute(){}, removeAttribute(){} },
    addEventListener: () => {},
  };
  const localStorage = {
    _data: store,
    getItem(k) { return store[k] ?? null; },
    setItem(k,v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; },
    clear() { for (const k of Object.keys(store)) delete store[k]; },
  };
  return { dom, elements, localStorage };
}

const appJsPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
const src = fs.readFileSync(appJsPath, 'utf8');

function makeSessionStore() {
  return {
    _s: {},
    getItem(k) { return (k in this._s) ? this._s[k] : null; },
    setItem(k,v) { this._s[k] = String(v); },
    removeItem(k) { delete this._s[k]; },
    clear() { this._s = {}; },
  };
}

function loadApp(dom, localStorage, opts, sessionStore) {
  opts = opts || {};
  var navLog = [];
  var win = {
    _currentView: '',
    _currentParam: null,
    innerWidth: 1280,
    history: {
      _state: null,
      pushState(s, t, u){ this._state = s; if (u !== undefined) { try { win.location.hash = u; } catch(e){} } },
      replaceState(s, t, u){ this._state = s; if (u !== undefined) { try { win.location.hash = u; } catch(e){} } },
      get state() { return this._state; },
    },
    location: { hash: opts.hash || '' },
    addEventListener:()=>{},
    dispatchEvent:()=>true,
    CustomEvent: function(){},
  };
  var API = { get: () => Promise.resolve({repos:[]}), post: () => Promise.resolve({}), scheduleProactiveRefresh: () => {} };
  var I18N = { t: (k) => k, getLang: () => 'zh' };
  var console_ = { log:()=>{}, error:()=>{}, warn:()=>{} };
  var sessionStorageMock = sessionStore || makeSessionStore();

  var sandbox = {
    document: dom,
    fmtLocalTime: function (v) { return v ? String(v).replace("T", " ").slice(0, 16) : "-"; },
    window: win,
    localStorage,
    sessionStorage: sessionStorageMock,
    API,
    I18N,
    console: console_,
    fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
    setTimeout, clearTimeout, setInterval, clearInterval,
    Date, JSON, Array, Object, String, Number, Boolean, Math, encodeURIComponent, decodeURIComponent,
    URLSearchParams,
    CustomEvent: function(){},
    AbortController: function(){ this.abort=()=>{}; this.signal={}; },
    renderSceneDetailLocal: function(){},
    renderSceneDetail: function(){},
    renderSceneMarket: function(){},
    renderAutopilot: function(){},
    renderAutopilotDetail: function(){},
    renderSkillDetail: function(){},
  };
  var keys = Object.keys(sandbox);
  var vals = keys.map(function(k){ return sandbox[k]; });
  var fn = new Function(...keys, src + '\n; return (typeof app !== "undefined") ? app : null;');
  var app = fn(...vals);

  if (app && app.nav) {
    var origNav = app.nav;
    app.nav = function(view, param) {
      navLog.push({view: view, param: param});
      return origNav.call(this, view, param);
    };
  }

  return { app: app, window: win, localStorage: localStorage, sessionStorage: sessionStorageMock, navLog: navLog };
}

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; console.log('  \u2713 ' + name); }
  catch(e) { failed++; console.log('  \u2717 ' + name + '\n    ' + e.message); }
}

console.log('Issue #278: 刷新后保持当前页面路由 — 回归测试\n');

test('renderReposFromData: hash=#coding → 导航到 coding（非 dash）', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#coding' }, ss);
  app.loadRepos(false);

  assert.strictEqual(win._currentView, 'coding',
    'hash=#coding 时 _currentView 应为 coding，实际为 ' + win._currentView);
  assert.strictEqual(win.location.hash, '#coding',
    'hash 应保持 #coding 不被覆写为 #dash，实际为 ' + win.location.hash);
});

test('renderReposFromData: 无 hash → 回退默认 dash', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '' }, ss);
  app.loadRepos(false);

  assert.strictEqual(win._currentView, 'dash',
    '无 hash 时应回退 dash，实际为 ' + win._currentView);
});

test('renderReposFromData: hash=#invalidview → 回退 dash', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#invalidview' }, ss);
  app.loadRepos(false);

  assert.strictEqual(win._currentView, 'dash',
    'hash=#invalidview 时应回退 dash，实际为 ' + win._currentView);
});

test('renderReposFromData: hash=#event/123 → 导航到 event，param=123', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#event/123' }, ss);
  app.loadRepos(false);

  assert.strictEqual(win._currentView, 'event',
    'hash=#event/123 时 _currentView 应为 event，实际为 ' + win._currentView);
  assert.strictEqual(String(win._currentParam), '123',
    '_currentParam 应为 123，实际为 ' + win._currentParam);
});

test('init: _currentView 已设 → 跳过重复 hash 导航', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ls.setItem('token', 'test-token');
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  ls.setItem('app_cache_ver', '32');
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#coding' }, ss);

  app.loadRepos(false);
  var navCountAfterLoad = navLog.length;
  assert.strictEqual(win._currentView, 'coding', 'loadRepos 后 _currentView 应为 coding');

  app.init();
  assert.strictEqual(navLog.length, navCountAfterLoad,
    'init() 在 _currentView 已设时不应再调用 nav，实际多调了 ' + (navLog.length - navCountAfterLoad) + ' 次');
  assert.strictEqual(win._currentView, 'coding',
    'init() 后 _currentView 应仍为 coding，实际为 ' + win._currentView);
});

test('场景: 用户在 coding 页刷新 → URL hash 保持 #coding 不变为 #dash', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#coding' }, ss);

  app.loadRepos(false);

  assert.strictEqual(win.location.hash, '#coding',
    '刷新后 hash 应保持 #coding，实际为 ' + win.location.hash);
  assert.strictEqual(win._currentView, 'coding',
    '刷新后 _currentView 应为 coding，实际为 ' + win._currentView);
});

test('renderReposFromData: hash=#scene-detail-local/abc → 导航到 scene-detail-local', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'o/r', owner:'o', name:'r'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [{full_name:'o/r', owner:'o', name:'r', is_joined:true}],
    ts: Date.now()
  }));
  var { app, window: win, navLog } = loadApp(dom, ls, { hash: '#scene-detail-local/abc' }, ss);
  app.loadRepos(false);
  assert.strictEqual(win._currentView, 'scene-detail-local',
    'hash=#scene-detail-local/abc 时 _currentView 应为 scene-detail-local，实际为 ' + win._currentView);
});

test('回归 #82: currentRepo 存在但不在列表中 → 保留用户选择不覆写', () => {
  var { dom, localStorage: ls } = makeDom();
  var ss = makeSessionStore();
  ss.setItem('currentRepo', JSON.stringify({fullName:'owner/repo-B', owner:'owner', name:'repo-B'}));
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [
      {full_name:'owner/repo-A', owner:'owner', name:'repo-A', is_joined:true},
      {full_name:'owner/repo-B', owner:'owner', name:'repo-B', is_joined:true},
    ],
    ts: Date.now()
  }));
  var { app } = loadApp(dom, ls, { hash: '' }, ss);
  app.loadRepos(false);
  var after = JSON.parse(ss.getItem('currentRepo'));
  assert.strictEqual(after.fullName, 'owner/repo-B',
    '刷新后 currentRepo 应保持 repo-B，实际为 ' + after.fullName);
});

console.log('\n' + passed + ' passed, ' + failed + ' failed');
process.exit(failed > 0 ? 1 : 0);
