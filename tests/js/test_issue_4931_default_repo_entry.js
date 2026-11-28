/*
 * Issue #4931 — 非仓库视图入口默认当前仓库
 *
 * 现象：新标签页直接打开 /#autopilot（或 #scene-market 等）时，sessionStorage
 * 无 currentRepo，仓库下拉停在占位态；首次点「项目场景/流水线」被 nav() 的仓库
 * 守卫拦下并误报 pick_first，要等 loadRepos() 顺带选中后才正常（往返一次）。
 *
 * 修复约束：
 *   1. ensureCurrentRepo() 是「无 currentRepo 时选中首个托管仓库」的唯一实现；
 *   2. _restoreNavAfterLogin() 命中非仓库视图且无 currentRepo 时，先 ensure 再 nav；
 *   3. 无托管仓库/接口失败时保持占位与原引导，不伪造默认仓库；
 *   4. 已有 currentRepo 不被覆写（Issue #82 语义）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'),
  'utf8',
);

function makeDom() {
  const store = {};
  const elements = {};
  const ids = ['repoSelect', 'tbOrgName', 'pageContent', 'mainView', 'sidebar', 'tb', 'pageTitle'];
  for (const id of ids) {
    elements[id] = {
      _id: id,
      classList: {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        toggle(c, f) { if (f === undefined) f = !this._set.has(c); f ? this._set.add(c) : this._set.delete(c); },
        contains(c) { return this._set.has(c); },
      },
      style: {},
      innerHTML: '',
      textContent: '',
      value: '',
      options: [],
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      removeAttribute: () => {},
      nextElementSibling: null,
      closest: () => null,
    };
  }
  const dom = {
    getElementById(id) { return elements[id] || null; },
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({
      style: {}, classList: elements.repoSelect.classList, textContent: '', innerHTML: '',
      appendChild: () => {}, remove() {}, querySelector: () => null,
    }),
    body: { appendChild: () => {} },
    documentElement: { setAttribute() {}, removeAttribute() {} },
    addEventListener: () => {},
  };
  const localStorage = {
    _data: store,
    getItem(k) { return k in store ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; },
    clear() { for (const k of Object.keys(store)) delete store[k]; },
  };
  return { dom, elements, localStorage };
}

function makeSessionStore() {
  return {
    _s: {},
    getItem(k) { return k in this._s ? this._s[k] : null; },
    setItem(k, v) { this._s[k] = String(v); },
    removeItem(k) { delete this._s[k]; },
    clear() { this._s = {}; },
  };
}

function loadApp(dom, localStorage, opts, sessionStore) {
  opts = opts || {};
  const calls = [];
  const managed = opts.managed === undefined ? { repos: [] } : opts.managed;
  const win = {
    _currentView: '',
    _currentParam: null,
    innerWidth: 1280,
    history: {
      _state: null,
      pushState(s, t, u) { this._state = s; if (u !== undefined) { try { win.location.hash = u; } catch (e) {} } },
      replaceState(s, t, u) { this._state = s; if (u !== undefined) { try { win.location.hash = u; } catch (e) {} } },
      get state() { return this._state; },
    },
    location: { hash: opts.hash || '' },
    addEventListener: () => {},
    dispatchEvent: () => true,
    CustomEvent: function () {},
  };
  const API = {
    get(p) {
      calls.push(p);
      if (p === '/repos/managed') {
        return managed instanceof Error ? Promise.reject(managed) : Promise.resolve(managed);
      }
      if (p === '/orgs') return Promise.resolve(opts.orgs || []);
      return Promise.resolve({});
    },
    post() { return Promise.resolve({}); },
    scheduleProactiveRefresh() {},
  };
  const sandbox = {
    document: dom,
    window: win,
    localStorage,
    sessionStorage: sessionStore,
    API,
    I18N: { t: (k) => k, getLang: () => 'zh' },
    fmtLocalTime: (v) => String(v || ''),
    console: { log() {}, error() {}, warn() {} },
    fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
    setTimeout, clearTimeout, setInterval, clearInterval,
    Date, JSON, Array, Object, String, Number, Boolean, Math,
    encodeURIComponent, decodeURIComponent, URLSearchParams,
    CustomEvent: function () {},
    AbortController: function () { this.abort = () => {}; this.signal = {}; },
    renderSceneDetailLocal() {}, renderSceneDetail() {}, renderSceneMarket() {},
    renderAutopilot() {}, renderAutopilotDetail() {}, renderSkillDetail() {},
  };
  const keys = Object.keys(sandbox);
  const vals = keys.map((k) => sandbox[k]);
  const fn = new Function(...keys, APP + '\n; return (typeof app !== "undefined") ? app : null;');
  const app = fn(...vals);
  return { app, window: win, localStorage, sessionStorage: sessionStore, calls };
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

async function main() {
  console.log('Issue #4931: 非仓库视图入口默认当前仓库 — 回归测试\n');

  // ── 源码级：唯一实现 + 入口先 ensure 再 nav ──
  check('ensureCurrentRepo 是唯一选中实现（renderReposFromData 复用）', function () {
    assert.ok(/function ensureCurrentRepo\(repos\)/.test(APP), '应存在 ensureCurrentRepo');
    const renderIdx = APP.indexOf('function renderReposFromData(repos)');
    assert.ok(renderIdx > 0, '应存在 renderReposFromData');
    const body = APP.slice(renderIdx, renderIdx + 5000);
    assert.ok(/_applyDefaultRepo\(managedRepos\[0\]\)/.test(body),
      'renderReposFromData 应复用统一实现，而不是保留第二份 sessionStorage 写入');
  });

  check('_restoreNavAfterLogin 非仓库视图入口先 ensureCurrentRepo 再 nav', function () {
    const start = APP.indexOf('function _restoreNavAfterLogin()');
    assert.ok(start > 0, '应存在 _restoreNavAfterLogin');
    const body = APP.slice(start, start + 5000);
    const guard = body.indexOf("noRepoViews.includes(view) && !currentRepo()");
    assert.ok(guard > 0, '非仓库视图且无 currentRepo 应有 ensure 分支');
    const ensure = body.indexOf('ensureCurrentRepo()', guard);
    assert.ok(ensure > guard, '分支内应调用 ensureCurrentRepo()');
    const nav = body.indexOf('nav(view, param)', ensure);
    assert.ok(nav > ensure, 'ensureCurrentRepo 必须先于 nav(view, param)');
  });

  // ── 行为级：ensureCurrentRepo ──
  {
    const { dom, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app, calls } = loadApp(dom, localStorage, {
      managed: { repos: [
        { full_name: 'acme/alpha', repo_key: 'gitcode:acme/alpha', org_id: 'org-1', is_org_repo: true },
        { full_name: 'acme/beta', repo_key: 'gitcode:acme/beta', org_id: 'org-1' },
      ] },
    }, ss);
    const cur = await app.ensureCurrentRepo();
    assert.ok(calls.indexOf('/repos/managed') >= 0, '无托管数据时应拉取 /repos/managed');
    assert.strictEqual(cur.fullName, 'acme/alpha', '应选中首个托管仓库');
    const saved = JSON.parse(ss.getItem('currentRepo'));
    assert.strictEqual(saved.fullName, 'acme/alpha');
    assert.strictEqual(saved.owner, 'acme');
    assert.strictEqual(saved.name, 'alpha');
    assert.strictEqual(saved.orgId, 'org-1');
    assert.strictEqual(saved.isOrgRepo, true, '组织仓库标识应落快照');
    check('无 currentRepo + 有托管仓库 → 选中首个并写 sessionStorage', function () {});
  }

  {
    const { dom, localStorage } = makeDom();
    const ss = makeSessionStore();
    ss.setItem('currentRepo', JSON.stringify({ fullName: 'keep/me', owner: 'keep', name: 'me' }));
    const { app, calls } = loadApp(dom, localStorage, {
      managed: { repos: [{ full_name: 'acme/alpha' }] },
    }, ss);
    const cur = await app.ensureCurrentRepo();
    assert.strictEqual(cur.fullName, 'keep/me', '已有选择应保持不变');
    assert.strictEqual(calls.indexOf('/repos/managed'), -1, '已有选择时不应再拉托管列表');
    check('已有 currentRepo → 不覆写（Issue #82）', function () {});
  }

  {
    const { dom, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app } = loadApp(dom, localStorage, { managed: { repos: [] } }, ss);
    const cur = await app.ensureCurrentRepo();
    assert.strictEqual(cur, null, '无托管仓库时返回 null');
    assert.strictEqual(ss.getItem('currentRepo'), null, '不得伪造默认仓库');
    check('无托管仓库 → 返回 null 且不写 currentRepo（保留引导）', function () {});
  }

  {
    const { dom, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app } = loadApp(dom, localStorage, { managed: new Error('502') }, ss);
    const cur = await app.ensureCurrentRepo();
    assert.strictEqual(cur, null, '接口失败时应静默返回 null');
    assert.strictEqual(ss.getItem('currentRepo'), null, '失败不得误设默认值');
    check('托管列表拉取失败 → 静默不改状态', function () {});
  }

  {
    const { dom, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app, calls } = loadApp(dom, localStorage, {}, ss);
    const cur = await app.ensureCurrentRepo([{ full_name: 'o/r', owner: 'o', name: 'r' }]);
    assert.strictEqual(cur.fullName, 'o/r');
    assert.strictEqual(calls.indexOf('/repos/managed'), -1, '传入列表时不应重复请求');
    check('传入托管列表 → 直接复用（renderReposFromData 路径）', function () {});
  }

  console.log('\n#4931 全部通过 (' + passed + ')');
}

main().catch(function (e) {
  console.error(e);
  process.exit(1);
});