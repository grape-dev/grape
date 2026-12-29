/*
 * Issue #4931 — 非仓库视图入口默认当前仓库
 *
 * 运行：node tests/js/test_issue_4931_default_repo_entry.js
 *
 * 现象：新标签页直接打开 /#autopilot（或 #scene-market 等）时，sessionStorage
 * 无 currentRepo，仓库下拉停在占位态；首次点「项目场景/流水线」被 nav() 的仓库
 * 守卫拦下并误报 pick_first，要等 loadRepos() 顺带选中后才正常（往返一次）。
 *
 * 修复约束：
 *   1. ensureCurrentRepo() 是「无 currentRepo 时选中首个托管仓库」的唯一实现；
 *   2. _restoreNavAfterLogin() 命中报告症状入口且无 currentRepo 时，先 ensure 再 nav；
 *   3. 无托管仓库/接口失败时保持占位与原引导，不伪造默认仓库；
 *   4. 已有 currentRepo 不被覆写（Issue #82 语义）；
 *   5. QA Spec-1：两条入口统一按 full_name 排序选首个，避免数据源/排序不同选到不同仓；
 *   6. QA Standards-1：默认仓库写入复用唯一上下文入口 _applyRepoState，不再分叉；
 *   7. QA Spec-3：自动选中收敛到症状入口，不改变 #repos 大厅/settings/tasks 初始状态；
 *   8. QA Standards-3：端到端覆盖 _restoreNavAfterLogin 的 ensure→nav 与下拉实际选中。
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
  const ids = ['repoSelect', 'tbOrgName', 'pageContent', 'mainView', 'sidebar', 'tb', 'pageTitle', 'repoTitle'];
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
      children: [],
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      removeAttribute: () => {},
      nextElementSibling: null,
      closest: () => null,
    };
  }
  // Issue #4962 之后 `_paintSidebarRepoOptions` 用
  // `option:not([value="__add__"])` 的数量判断「真实仓库是否一条都没有」；
  // 默认 mock 返回空数组会让它误判为空并清掉 currentRepo（旧断言因此失败）。
  // 这里让下拉至少有真实选项。
  elements.repoSelect.querySelectorAll = (sel) =>
    sel === 'option:not([value="__add__"])' ? [{}, {}] : [];
  // 下拉选项由 `sel.innerHTML = '<option ...>'` 生成；mock 不解析 DOM，这里
  // 按 option 标签解析出 value/data-rk，并让 selectedIndex 同步 value——
  // `_selectRepoOption` 只写 selectedIndex（Issue #4962 起 value 用 repo_key）。
  const _rs = elements.repoSelect;
  let _rsHTML = '';
  Object.defineProperty(_rs, 'innerHTML', {
    configurable: true,
    get() { return _rsHTML; },
    set(v) {
      _rsHTML = String(v);
      _rs.options = [..._rsHTML.matchAll(/<option value="([^"]*)"([^>]*)>/g)].map((m) => ({
        value: m[1],
        _rk: (m[2].match(/data-rk="([^"]*)"/) || [])[1] || '',
        selected: /\sselected(=|\s|$)/.test(m[2]),
        getAttribute(name) { return name === 'data-rk' ? this._rk : null; },
      }));
      // 与真实浏览器一致：带 selected 的 option 成为当前选项。
      _rs._selectedIndex = _rs.options.findIndex((o) => o.selected);
      _rs.value = _rs._selectedIndex >= 0 ? _rs.options[_rs._selectedIndex].value : '';
    },
  });
  Object.defineProperty(_rs, 'selectedIndex', {
    configurable: true,
    get() { return _rs._selectedIndex == null ? -1 : _rs._selectedIndex; },
    set(i) {
      _rs._selectedIndex = i;
      const opt = _rs.options[i];
      if (opt) _rs.value = opt.value;
    },
  });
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
    __repoPlatformLinks: opts.links === undefined
      ? { source: 'table', has_any: true }
      : opts.links,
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
    fmtTimestamp8: (v) => String(v || ''),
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

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

const tick = () => new Promise((r) => setTimeout(r, 0));

async function main() {
  console.log('Issue #4931: 非仓库视图入口默认当前仓库 — 回归测试\n');

  // ── 源码级：唯一实现 + 入口先 ensure 再 nav ──
  check('ensureCurrentRepo 是唯一选中实现（renderReposFromData 复用）', function () {
    assert.ok(/function ensureCurrentRepo\(repos\)/.test(APP), '应存在 ensureCurrentRepo');
    const renderIdx = APP.indexOf('function renderReposFromData(repos)');
    assert.ok(renderIdx > 0, '应存在 renderReposFromData');
    const body = APP.slice(renderIdx, renderIdx + 5000);
    assert.ok(/_applyDefaultRepo\(_pickDefaultRepo\(managedRepos\)\)/.test(body),
      'renderReposFromData 应复用统一排序选择器，而不是保留第二份 sessionStorage 写入');
  });

  check('_restoreNavAfterLogin 症状入口先 ensureCurrentRepo 再 nav，且带失败兜底', function () {
    const start = APP.indexOf('function _restoreNavAfterLogin()');
    assert.ok(start > 0, '应存在 _restoreNavAfterLogin');
    const body = APP.slice(start, start + 5000);
    const guard = body.indexOf('AUTO_DEFAULT_REPO_VIEWS.indexOf(view) >= 0 && !currentRepo()');
    assert.ok(guard > 0, '症状入口且无 currentRepo 应有 ensure 分支');
    const ensure = body.indexOf('ensureCurrentRepo()', guard);
    assert.ok(ensure > guard, '分支内应调用 ensureCurrentRepo()');
    const nav = body.indexOf('nav(view, param', ensure);
    assert.ok(nav > ensure, 'ensureCurrentRepo 必须先于 nav(view, param[, opts])');
    const catchIdx = body.indexOf('.catch(function () { nav(view, param', nav);
    assert.ok(catchIdx > nav, 'ensure 失败时仍应 nav，避免卡在 loading 占位');
  });

  check('自动选中收敛到症状入口，不覆盖 #repos 大厅/settings/tasks（Spec-3）', function () {
    const m = APP.match(/const AUTO_DEFAULT_REPO_VIEWS = \[([^\]]*)\]/);
    assert.ok(m, '应存在 AUTO_DEFAULT_REPO_VIEWS 收敛常量');
    const views = m[1].split(',').map((s) => s.trim().replace(/^['"]|['"]$/g, '')).filter(Boolean);
    assert.ok(views.indexOf('autopilot') >= 0, '应覆盖报告入口 #autopilot');
    assert.ok(views.indexOf('scene-market') >= 0, '应覆盖报告入口 #scene-market');
    ['repos', 'settings', 'tasks', 'runtimes', 'account'].forEach(function (v) {
      assert.strictEqual(views.indexOf(v), -1, '不应把 ' + v + ' 纳入自动选中');
    });
  });

  check('_applyDefaultRepo 复用唯一上下文入口 _applyRepoState（Standards-1）', function () {
    const i = APP.indexOf('function _applyDefaultRepo(');
    assert.ok(i > 0, '应存在 _applyDefaultRepo');
    const body = APP.slice(i, i + 600);
    assert.ok(/_applyRepoState\(/.test(body), '默认仓库写入应复用 _applyRepoState');
    assert.ok(!/sessionStorage\.setItem\('currentRepo'/.test(body), '不应再维护第二份 currentRepo 写入');
  });

  check('ensureCurrentRepo 失败时 console.warn（Standards-2）', function () {
    const body = fnBody(APP, 'ensureCurrentRepo');
    assert.ok(/console\.warn\('\[ensureCurrentRepo\]/.test(body), '拉取失败应留下日志线索');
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
    // 后端 /repos/managed 按 full_name 排序；此处故意乱序验证选择器自身排序口径。
    const { app } = loadApp(dom, localStorage, {
      managed: { repos: [
        { full_name: 'z/bbb', repo_key: 'gitee:z/bbb' },
        { full_name: 'a/aaa', repo_key: 'gitcode:a/aaa' },
        { full_name: 'm/mmm', repo_key: 'github:m/mmm' },
      ] },
    }, ss);
    const cur = await app.ensureCurrentRepo();
    assert.strictEqual(cur.fullName, 'a/aaa', '跨平台前缀应按 full_name 升序取首个（Spec-1）');
    check('默认仓库选择不依赖数据源原始顺序（Spec-1 full_name 排序）', function () {});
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
    const cur = await app.ensureCurrentRepo([
      { full_name: 'o/z', owner: 'o', name: 'z' },
      { full_name: 'o/a', owner: 'o', name: 'a' },
    ]);
    assert.strictEqual(cur.fullName, 'o/a', '传入列表也应统一排序取首个');
    assert.strictEqual(calls.indexOf('/repos/managed'), -1, '传入列表时不应重复请求');
    check('传入托管列表 → 直接复用（renderReposFromData 路径）', function () {});
  }

  // ── 端到端：_restoreNavAfterLogin → ensure → nav（Standards-3）──
  {
    const { dom, elements, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app, window } = loadApp(dom, localStorage, {
      hash: '#autopilot',
      managed: { repos: [{ full_name: 'acme/alpha', repo_key: 'gitcode:acme/alpha', org_id: 'org-1' }] },
    }, ss);
    app._restoreNavAfterLogin();
    await tick(); await tick();
    const saved = JSON.parse(ss.getItem('currentRepo') || 'null');
    assert.ok(saved && saved.fullName === 'acme/alpha', '#autopilot 入口应自动确定默认仓库');
    // Issue #4962 起下拉 value 用 repo_key（同名仓跨平台隔离），不再是裸 full_name。
    const _selOpt = elements.repoSelect.options[elements.repoSelect.selectedIndex] || {};
    assert.strictEqual(_selOpt._rk || _selOpt.value, 'gitcode:acme/alpha',
      '仓库下拉应实际选中默认仓库');
    assert.strictEqual(window._currentView, 'autopilot', 'ensure 后应继续 nav 到入口视图而非卡在 loading');
    check('#autopilot 入口：ensure → nav 且下拉实际选中（端到端）', function () {});
  }

  {
    const { dom, elements, localStorage } = makeDom();
    const ss = makeSessionStore();
    const { app, window } = loadApp(dom, localStorage, {
      hash: '#repos',
      managed: { repos: [{ full_name: 'acme/alpha', repo_key: 'gitcode:acme/alpha' }] },
    }, ss);
    app._restoreNavAfterLogin();
    await tick(); await tick();
    assert.strictEqual(ss.getItem('currentRepo'), null, '#repos 大厅不应被自动写入默认仓库（Spec-3）');
    assert.notStrictEqual(elements.repoSelect.value, 'acme/alpha', '#repos 大厅下拉不应被自动选中');
    assert.strictEqual(window._currentView, 'repos', '#repos 大厅应正常进入');
    check('#repos 大厅入口：跳过自动选中，保持原初始状态（Spec-3 端到端）', function () {});
  }

  console.log('\n#4931 全部通过 (' + passed + ')');
}

main().catch(function (e) {
  console.error(e);
  process.exit(1);
});
