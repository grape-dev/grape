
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
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      nextElementSibling: null,
      closest: () => null,
      options: [],
      selectedIndex: -1,
      dataset: {},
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

function loadApp(dom, localStorage) {
  const window = { _currentView: '', history: { pushState(){}, replaceState(){}, state: null }, location: { hash:'' }, addEventListener:()=>{} };
  const API = { get: () => Promise.resolve({repos:[]}), post: () => Promise.resolve({}) };
  const I18N = { t: (k) => k, getLang: () => 'zh' };
  const console_ = { log:()=>{}, error:()=>{}, warn:()=>{} };

  const sandbox = {
    document: dom,
    fmtLocalTime: (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '-'),
    window,
    localStorage,
    sessionStorage: localStorage,
    API,
    I18N,
    console: console_,
    fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
    setTimeout, clearTimeout, setInterval, clearInterval,
    Date, JSON, Array, Object, String, Number, Boolean, Math, encodeURIComponent, decodeURIComponent,
    URLSearchParams,
    CustomEvent: function(){},
    AbortController: function(){ this.abort=()=>{}; this.signal={}; },
  };
  const keys = Object.keys(sandbox);
  const vals = keys.map(k => sandbox[k]);
  const fn = new Function(...keys, src + '\n; return (typeof app !== "undefined") ? app : null;');
  const app = fn(...vals);
  return { app, window, localStorage };
}

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; console.log('  ✓ ' + name); }
  catch(e) { failed++; console.log('  ✗ ' + name + '\n    ' + e.message); }
}

console.log('Issue #82: 仓库刷新不跳变 — 回归测试\n');

test('renderReposFromData: currentRepo 存在但不在列表中 → 保留用户选择', () => {
  const { dom, localStorage: ls } = makeDom();
  ls.setItem('currentRepo', JSON.stringify({fullName:'owner/repo-B', owner:'owner', name:'repo-B'}));
  const { app } = loadApp(dom, ls);

  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [
      {full_name:'owner/repo-A', owner:'owner', name:'repo-A', is_joined:true},
      {full_name:'owner/repo-B', owner:'owner', name:'repo-B', is_joined:true},
    ],
    ts: Date.now()
  }));
  app.loadRepos(false);

  const after = JSON.parse(ls.getItem('currentRepo'));
  assert.strictEqual(after.fullName, 'owner/repo-B',
    '刷新后 currentRepo 被覆写为 ' + after.fullName + '（预期 owner/repo-B）');
});

test('renderReposFromData: 无 currentRepo → 默认选 managedRepos[0]（首次登录）', () => {
  const { dom, localStorage: ls } = makeDom();
  ls.removeItem('currentRepo');
  const { app } = loadApp(dom, ls);
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [
      {full_name:'owner/repo-A', owner:'owner', name:'repo-A', is_joined:true},
      {full_name:'owner/repo-B', owner:'owner', name:'repo-B', is_joined:true},
    ],
    ts: Date.now()
  }));
  app.loadRepos(false);
  const after = JSON.parse(ls.getItem('currentRepo'));
  assert.ok(after, '首次登录应设置 currentRepo');
  assert.strictEqual(after.fullName, 'owner/repo-A', '首次登录应选 managedRepos[0]');
});

test('loadRepos cachedRepos 路径: _currentView 已设 → 不调 renderReposFromData（走 initSidebarRepos）', () => {
  const { dom, localStorage: ls } = makeDom();
  ls.setItem('currentRepo', JSON.stringify({fullName:'owner/repo-B', owner:'owner', name:'repo-B'}));
  const ctx = loadApp(dom, ls);
  const { app, window } = ctx;
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [
      {full_name:'owner/repo-A', owner:'owner', name:'repo-A', is_joined:true},
    ],
    ts: Date.now()
  }));
  window._currentView = 'dash';
  app.loadRepos(false);
  const after = JSON.parse(ls.getItem('currentRepo'));
  assert.strictEqual(after.fullName, 'owner/repo-B',
    '_currentView 守卫应阻止 renderReposFromData 覆写 currentRepo');
});

test('场景: 切换到非首位仓库后刷新 → currentRepo 保持不变', () => {
  const { dom, localStorage: ls } = makeDom();
  const { app, window } = loadApp(dom, ls);
  ls.setItem('repo_member_cache', JSON.stringify({
    repos: [
      {full_name:'o/r1', owner:'o', name:'r1', is_joined:true},
      {full_name:'o/r2', owner:'o', name:'r2', is_joined:true},
      {full_name:'o/r3', owner:'o', name:'r3', is_joined:true},
    ],
    ts: Date.now()
  }));
  ls.removeItem('currentRepo');
  app.loadRepos(false);
  assert.strictEqual(JSON.parse(ls.getItem('currentRepo')).fullName, 'o/r1', '首次应选 r1');

  ls.setItem('currentRepo', JSON.stringify({fullName:'o/r3', owner:'o', name:'r3'}));
  window._currentView = 'dash';
  app.loadRepos(false);
  assert.strictEqual(JSON.parse(ls.getItem('currentRepo')).fullName, 'o/r3',
    '刷新后仓库应保持 r3，不跳变为 r1');
});

console.log('\n' + passed + ' passed, ' + failed + ' failed');
process.exit(failed > 0 ? 1 : 0);
