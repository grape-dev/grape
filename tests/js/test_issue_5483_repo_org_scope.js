/*
 * Issue #5483 回归测试：组织切换 / 大厅选仓后仓库上下文未同步
 *
 * 运行：node tests/js/test_issue_5483_repo_org_scope.js
 *
 * 验证点（对应验收标准）：
 *   1. _scopedRepoList / _repoInScope 是唯一组织作用域入口：
 *      团队组织只保留本组织仓库；个人空间只保留个人仓库（归属团队组织的仓库，
 *      无论是否为组织自动仓库，都不出现在个人空间）。
 *   2. _syncRepoPickerTrigger：作用域外的当前仓库不得留在标签上（回落「选择仓库...」），
 *      作用域内才显示仓库名（禁止 selectedIndex 兜底）。
 *   3. ensureCurrentRepo：作用域外仓库被丢弃，只有作用域外仓库时返回 null 且不写 currentRepo。
 *   4. nav(..., {orgEmpty:true})：进入组织空态，不发起 dashboard/仓库请求。
 *   5. switchOrg 到 0 仓库组织：清空旧仓库、进入空态、不发起跨组织 dashboard 请求。
 *   6. _syncOrgFromRepo：显式选仓按仓库归属反向对齐组织（含个人空间选中团队仓库）；未知归属不切。
 */

const assert = require('assert');
const path = require('path');
const fs = require('fs');

const OLD_REPO = 'a-org/a-repo';
const ORG_A = { id: 'A', name: '组织A', is_personal: false };
const ORG_B = { id: 'B', name: '组织B', is_personal: false };
const ORG_P = { id: 'P', name: '个人空间', is_personal: true };
const ORG_E = { id: 'E', name: '空组织E', is_personal: false };

function makeEl(id) {
  return {
    _id: id,
    style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    innerHTML: '',
    textContent: '',
    value: '',
    options: [],
    children: [],
    disabled: false,
    hidden: false,
    querySelector: () => null,
    querySelectorAll: () => { const a = []; a.forEach = Array.prototype.forEach; return a; },
    addEventListener: () => {},
    setAttribute: () => {},
    removeAttribute: function (attr) { this._removedAttrs = this._removedAttrs || {}; this._removedAttrs[attr] = true; },
    hasAttribute: function (attr) { return !(this._removedAttrs && this._removedAttrs[attr]); },
    getAttribute: function () { return null; },
    appendChild: () => {},
    remove: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    focus: () => {},
  };
}

function makeDom() {
  const elements = {};
  const ids = [
    'tbOrgName', 'tbOrgBtn', 'tbOrgMenu', 'orgSelect', 'pageTitle', 'repoTitle',
    'toast', 'pageContent', 'sidebar', 'tb', 'mainView', 'repoSelect',
    'repoPickerLabel', 'repoPickerBtn', 'repoPickerPanel', 'repoOrgBadge',
    'repoSearch', 'repoSearchClear', 'repoProviderChips', 'repoPickerList',
    'userRole', 'lobbyOrgName', 'lobbyOrgDropdown', 'lobbyOrgMenu', 'tbUserMenu',
    'nav-dash', 'nav-scene-market',
  ];
  for (const id of ids) elements[id] = makeEl(id);
  const dom = {
    getElementById(id) { return elements[id] || null; },
    querySelector: () => null,
    querySelectorAll: () => { const a = []; a.forEach = Array.prototype.forEach; return a; },
    createElement: () => makeEl('created'),
    body: { appendChild: () => {} },
    documentElement: { setAttribute() {}, removeAttribute() {} },
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  return { dom, elements };
}

function makeStorage() {
  const store = {};
  return {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
    clear: () => { for (const k in store) delete store[k]; },
  };
}

function makeApi(opts) {
  const o = opts || {};
  const calls = [];
  return {
    calls,
    get(url) {
      calls.push(url);
      if (url === '/orgs') return Promise.resolve(o.orgs || []);
      if (url === '/repos/member') return Promise.resolve({ repos: o.member || [] });
      if (url === '/repos/managed') return Promise.resolve({ repos: o.managed || [] });
      if (url === '/auth/profile') return Promise.resolve({ nickname: 'Test', username: 'test', managed_repos: [] });
      if (url.indexOf('/dashboard/') === 0) return Promise.resolve({ _scenes: [], role: 'Member' });
      if (url.indexOf('/scenes/with-pipeline') === 0) return Promise.resolve({ scenes: [], total: 0 });
      return Promise.resolve({});
    },
    put: () => Promise.resolve({}),
    del: () => Promise.resolve({}),
    post: () => Promise.resolve({}),
    scheduleProactiveRefresh: () => {},
  };
}

function loadApp(dom, storage, api, i18n) {
  global.document = dom;
  global.fmtLocalTime = (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '-');
  global.fmtTimestamp8 = (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '-');
  global.localStorage = storage;
  global.sessionStorage = makeStorage();
  global.API = api;
  global.I18N = {
    t: (k) => {
      const table = Object.assign({
        'app.repo.select': '选择仓库...',
        'app.repo.org_scope_empty': '该组织暂无仓库',
        'app.repo.org_empty_hint': '当前组织下没有可用的仓库，请切换组织或前往仓库大厅选择其它组织的仓库',
        'app.repo.back_to_select': '返回仓库选择',
        'app.repo.pick_first': '请先在仓库下拉里选择一个仓库',
        'app.repo.add_new': '新增仓库托管',
        'app.repo.no_match': '无匹配仓库',
        'organizations.switch_org.no_repos': '该组织下暂无托管仓库',
        'organizations.switch_org.success': '已切换组织',
        'organizations.switch_org.current': '当前已是该组织',
        'organizations.my_orgs': '我的组织',
        'app.current_project': '当前项目',
        'common.loading': '加载中...',
        'common.load_failed': '加载失败',
      }, i18n || {});
      return table[k] || k;
    },
    getLang: () => 'zh',
  };
  global.window = {
    _currentView: '',
    __orgsList: [],
    _orgMetaById: {},
    location: { hash: '', href: '', search: '', pathname: '/' },
    history: { pushState: () => {}, replaceState: () => {} },
    addEventListener: () => {},
    dispatchEvent: () => {},
    innerWidth: 1024,
    innerHeight: 768,
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
  };
  global.requestAnimationFrame = (fn) => setTimeout(fn, 0);
  global.AbortController = function () { this.signal = {}; this.abort = () => {}; };
  global.URLSearchParams = URLSearchParams;
  global.$ = (id) => dom.getElementById(id);

  const appPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
  const code = fs.readFileSync(appPath, 'utf-8');
  const fn = new Function(code + '\nreturn typeof app !== "undefined" ? app : null;');
  return fn();
}

function seedOrgs(storage, appOrgs) {
  global.window.__orgsList = appOrgs;
  global.window._orgMetaById = {};
  appOrgs.forEach((o) => { global.window._orgMetaById[String(o.id)] = o; });
}

function wait(ms) { return new Promise((r) => setTimeout(r, ms || 30)); }

async function runTests() {
  console.log('Running Issue #5483 tests...\n');

  // Test 1: 组织作用域过滤
  {
    const { dom } = makeDom();
    const storage = makeStorage();
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);
    const repos = [
      { full_name: 'a-org/a-repo', org_id: 'A', is_org_repo: true },
      { full_name: 'b-org/b-repo', org_id: 'B', is_org_repo: true },
      // 用户个人名下、被团队组织关联的普通仓库：归属仍是团队组织 A。
      { full_name: 'a-org/a-linked', org_id: 'A' },
      { full_name: 'p-org/p-repo', org_id: 'P' },
    ];
    storage.setItem('current_org_id', 'A');
    let scoped = app._scopedRepoList(repos);
    assert.deepStrictEqual(scoped.map((r) => r.full_name), ['a-org/a-repo', 'a-org/a-linked'],
      '团队组织A只应保留A仓库（含被关联的普通仓库）');
    assert.strictEqual(app._repoInScope(repos[0]), true);
    assert.strictEqual(app._repoInScope(repos[1]), false, 'B仓库应被A作用域排除');

    storage.setItem('current_org_id', 'P');
    scoped = app._scopedRepoList(repos);
    assert.deepStrictEqual(scoped.map((r) => r.full_name), ['p-org/p-repo'],
      '个人空间只保留个人仓库，归属团队组织的仓库不出现');
    assert.strictEqual(app._repoInScope(repos[2]), false,
      '被团队组织关联的普通仓库不得在个人空间可选（跨组织选仓根因）');
    console.log('  ✅ Test 1: _scopedRepoList/_repoInScope scope filtering');
  }

  // Test 1b: 仓库下拉按当前空间隔离（个人空间不得出现其它组织的仓库）
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'P');
    const api = makeApi({
      orgs: [ORG_P, ORG_A, ORG_B],
      managed: [
        { full_name: 'a-org/a-repo', org_id: 'A', is_org_repo: true },
        { full_name: 'a-org/a-linked', org_id: 'A' },
        { full_name: 'p-org/p-repo', org_id: 'P' },
      ],
    });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);

    await app.initSidebarRepos();
    const html = elements.repoSelect.innerHTML;
    assert.ok(html.indexOf('p-org/p-repo') >= 0, '个人空间下拉应包含个人仓库');
    assert.ok(html.indexOf('a-org/a-repo') < 0, '个人空间下拉不得出现团队组织仓库');
    assert.ok(html.indexOf('a-org/a-linked') < 0, '个人空间下拉不得出现团队组织关联的仓库');
    console.log('  ✅ Test 1b: sidebar repo dropdown isolated by current space');
  }

  // Test 2: 标签作用域校验
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'A');
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);

    // 作用域内
    global.sessionStorage.setItem('currentRepo', JSON.stringify({ fullName: 'a-org/a-repo', repoKey: '', orgId: 'A' }));
    app._syncRepoPickerTrigger();
    assert.strictEqual(elements.repoPickerLabel.textContent, 'a-org/a-repo', '作用域内应显示仓库名');

    // 作用域外（组织A上下文 + 组织B仓库）
    global.sessionStorage.setItem('currentRepo', JSON.stringify({ fullName: 'b-org/b-repo', repoKey: '', orgId: 'B' }));
    app._syncRepoPickerTrigger();
    assert.strictEqual(elements.repoPickerLabel.textContent, '选择仓库...', '作用域外标签须回落占位文案');
    console.log('  ✅ Test 2: _syncRepoPickerTrigger respects org scope');
  }

  // Test 3: ensureCurrentRepo 丢弃作用域外仓库
  {
    const { dom } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'A');
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);
    storage.setItem('currentRepo', JSON.stringify({ fullName: 'b-org/b-repo', repoKey: '', orgId: 'B' }));
    global.sessionStorage.removeItem('currentRepo');

    const onlyB = [{ full_name: 'b-org/b-repo', org_id: 'B' }];
    const picked = await app.ensureCurrentRepo(onlyB);
    assert.strictEqual(picked, null, '只有作用域外仓库时应返回 null，不得跨组织补仓');
    assert.ok(!global.sessionStorage.getItem('currentRepo'), '不得写入作用域外 currentRepo');

    const withA = [
      { full_name: 'b-org/b-repo', org_id: 'B' },
      { full_name: 'a-org/a-repo', org_id: 'A', repo_owner: 'a-org', repo_name: 'a-repo', repo_key: '' },
    ];
    const picked2 = await app.ensureCurrentRepo(withA);
    assert.ok(picked2 && picked2.fullName === 'a-org/a-repo', '有作用域内仓库时应选它');
    console.log('  ✅ Test 3: ensureCurrentRepo filters out-of-scope repos');
  }

  // Test 4: nav orgEmpty 进入空态且不发仓库请求
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'A');
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);
    global.sessionStorage.removeItem('currentRepo');

    app.nav('dash', null, { orgEmpty: true });
    await wait(30);
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织暂无仓库') >= 0, '应渲染组织空态');
    assert.strictEqual(elements.repoTitle.textContent, '', '空态不得显示旧仓库标题');
    assert.ok(!api.calls.some((u) => u.indexOf('/dashboard/') === 0), '空态不得发起 dashboard 请求');
    assert.ok(!api.calls.includes('/repos/managed'), '空态不得自动补拉仓库');
    console.log('  ✅ Test 4: nav(orgEmpty) renders empty state without repo requests');
  }

  // Test 5: switchOrg 到 0 仓库组织清空旧仓库
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'B');
    const api = makeApi({
      orgs: [ORG_P, ORG_A, ORG_B],
      member: [],
      managed: [{ full_name: 'a-org/a-repo', org_id: 'A', is_org_repo: true }],
    });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);
    global.sessionStorage.setItem('currentRepo', JSON.stringify({ fullName: OLD_REPO, repoKey: '', orgId: 'A' }));
    global.window._currentView = 'dash';

    app.switchOrg('P');
    await wait(120);

    assert.strictEqual(global.sessionStorage.getItem('currentRepo'), null, '切到 0 仓库组织须清空 currentRepo');
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织暂无仓库') >= 0, '应进入组织空态');
    assert.ok(elements.pageContent.innerHTML.indexOf(OLD_REPO) < 0, '空态不得残留上一个仓库名');
    assert.strictEqual(elements.repoPickerLabel.textContent, '选择仓库...', '标签须回落占位文案');
    assert.ok(!api.calls.some((u) => u.indexOf('/dashboard/') === 0), '切组织空态不得发起 dashboard 请求');
    console.log('  ✅ Test 5: switchOrg to empty org clears stale repo');
  }

  // Test 5b: 切到 0 仓库「团队」组织（_enterTeamOrgWorkbench 路径）同样清旧仓、顶栏同步
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'B');
    const api = makeApi({
      orgs: [ORG_P, ORG_A, ORG_B, ORG_E],
      member: [],
      managed: [{ full_name: 'a-org/a-repo', org_id: 'A', is_org_repo: true }],
    });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B, ORG_E]);
    global.sessionStorage.setItem('currentRepo', JSON.stringify({ fullName: OLD_REPO, repoKey: '', orgId: 'A' }));
    global.window._currentView = 'dash';

    app.switchOrg('E');
    await wait(150);

    assert.strictEqual(global.sessionStorage.getItem('currentRepo'), null, '切到 0 仓库团队组织须清空 currentRepo');
    assert.ok(!api.calls.some((u) => u.indexOf('/dashboard/') === 0), '团队空组织不得沿用旧仓发 dashboard 请求');
    assert.strictEqual(elements.tbOrgName.textContent, '空组织E', '顶栏组织名应同步为目标团队组织');
    console.log('  ✅ Test 5b: switchOrg to empty team org clears stale repo + updates top bar');
  }

  // Test 6: 显式选仓按仓库归属反向对齐（含个人空间选中团队仓库）；未知归属不切
  {
    const { dom } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'A');
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);

    let switched = app._syncOrgFromRepo('B');
    assert.strictEqual(switched, true, '团队组织A选B仓库应切到B');
    assert.strictEqual(storage.getItem('current_org_id'), 'B');

    storage.setItem('current_org_id', 'A');
    assert.strictEqual(app._syncOrgFromRepo('A'), false, '同组织不切换');

    // 个人空间选中团队仓库：必须切到该团队，否则仓库与组织不一致，
    // 按组织取数的列表/派发会沿用个人空间缓存（Issue #6879）。
    storage.setItem('current_org_id', 'P');
    assert.strictEqual(app._syncOrgFromRepo('A'), true, '个人空间选中团队仓库应切到该团队');
    assert.strictEqual(storage.getItem('current_org_id'), 'A');

    // 团队组织显式选「个人归属仓库」：切到个人空间（个人空间只呈现个人仓库），
    // 否则该仓库会被作用域判定清掉并静默替换成团队默认仓（QA 第二轮 AC3）。
    storage.setItem('current_org_id', 'A');
    assert.strictEqual(app._syncOrgFromRepo('P'), true, '团队组织选个人归属仓库应切到个人空间');
    assert.strictEqual(storage.getItem('current_org_id'), 'P');

    storage.setItem('current_org_id', 'A');
    assert.strictEqual(app._syncOrgFromRepo('unknown-org'), false, '归属未知不切换');
    assert.strictEqual(storage.getItem('current_org_id'), 'A');
    console.log('  ✅ Test 6: _syncOrgFromRepo aligns org to selected repo from any space');
  }

  // Test 7: 刷新/深链进入 0 仓库组织后，#tasks/#autopilot（NO_REPO_VIEWS）
  // 不得再读上一个组织的 currentRepo。
  {
    const { dom } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'E');
    const api = makeApi({ orgs: [ORG_P, ORG_A, ORG_B, ORG_E] });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B, ORG_E]);
    global.window.__repoPlatformLinks = { source: 'table', has_any: true };

    const seen = [];
    function record(view, param) {
      seen.push({ view, param, repo: global.sessionStorage.getItem('currentRepo') });
    }
    global.window.renderTasks = (param) => record('tasks', param);
    global.renderTasks = (param) => record('tasks', param);
    global.renderAutopilot = () => record('autopilot', null);

    global.sessionStorage.setItem('currentRepo',
      JSON.stringify({ fullName: 'b-org/b-repo', repoKey: '', orgId: 'B' }));
    app.nav('tasks', '123');
    await wait(10);
    assert.strictEqual(global.sessionStorage.getItem('currentRepo'), null,
      '#tasks 刷新/深链进空组织须清掉作用域外 currentRepo');
    assert.strictEqual(app.currentRepo(), null, 'currentRepo() 不应再返回作用域外仓库');
    assert.strictEqual(seen[seen.length - 1].repo, null, 'tasks 渲染时不得带旧组织仓库');

    global.sessionStorage.setItem('currentRepo',
      JSON.stringify({ fullName: 'b-org/b-repo', repoKey: '', orgId: 'B' }));
    app.nav('autopilot');
    await wait(10);
    assert.strictEqual(global.sessionStorage.getItem('currentRepo'), null,
      '#autopilot 刷新/深链进空组织须清掉作用域外 currentRepo');
    assert.strictEqual(seen[seen.length - 1].repo, null, 'autopilot 渲染时不得带旧组织仓库');
    assert.ok(!api.calls.some((u) => u.indexOf('/autopilot/tasks') === 0 || u.indexOf('/dashboard/') === 0),
      '不得按旧组织仓库发起仓库级请求');
    console.log('  ✅ Test 7: #tasks/#autopilot ignore out-of-scope repo on empty-org refresh');
  }

  // Test 8: 刷新进入 0 仓库组织的仓库维度视图（#dash）落组织空态，
  // 并统一清空 currentRepo 与 _currentParam。
  {
    const { dom, elements } = makeDom();
    const storage = makeStorage();
    storage.setItem('current_org_id', 'E');
    const api = makeApi({
      orgs: [ORG_P, ORG_A, ORG_B, ORG_E],
      member: [],
      managed: [{ full_name: 'b-org/b-repo', org_id: 'B', is_org_repo: true }],
    });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B, ORG_E]);
    global.window.__repoPlatformLinks = { source: 'table', has_any: true };
    global.sessionStorage.setItem('currentRepo',
      JSON.stringify({ fullName: 'b-org/b-repo', repoKey: '', orgId: 'B' }));
    global.window._currentParam = 'stale-param';

    app.nav('dash');
    await wait(50);
    assert.strictEqual(global.sessionStorage.getItem('currentRepo'), null,
      '仓库维度视图刷新进空组织须清 currentRepo');
    assert.strictEqual(global.window._currentParam, null, '空态须清 _currentParam');
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织暂无仓库') >= 0, '应渲染组织空态');
    assert.ok(!api.calls.some((u) => u.indexOf('/dashboard/') === 0), '空态不得发起 dashboard 请求');
    console.log('  ✅ Test 8: empty org refresh clears repo + param, renders empty state');
  }

  // Test 9: 大厅选仓先对齐组织再 nav；选仓后刷新不被旧组织默认仓覆盖。
  {
    const { dom, elements } = makeDom();
    // 让下拉自愈逻辑看到真实仓库项（否则空列表会主动清 currentRepo）。
    elements.repoSelect.querySelectorAll = () => { const a = [{}]; a.forEach = Array.prototype.forEach; return a; };
    const storage = makeStorage();
    storage.setItem('current_org_id', 'A');
    const api = makeApi({
      orgs: [ORG_P, ORG_A, ORG_B],
      managed: [
        { full_name: 'a-org/a-repo', org_id: 'A', repo_owner: 'a-org', repo_name: 'a-repo', repo_key: '', is_org_repo: true },
        { full_name: 'b-org/b-repo', org_id: 'B', repo_owner: 'b-org', repo_name: 'b-repo', repo_key: '', is_org_repo: false },
      ],
    });
    const app = loadApp(dom, storage, api);
    seedOrgs(storage, [ORG_P, ORG_A, ORG_B]);
    global.renderDashboard = () => {};
    global.window.renderDashboard = global.renderDashboard;

    // 复刻大厅 selectRepo 修复后的时序：写入（可能无 orgId）→ 等 initSidebarRepos
    // 回填/对齐 → nav('dash')。
    global.sessionStorage.setItem('currentRepo', JSON.stringify({
      fullName: 'b-org/b-repo', owner: 'b-org', name: 'b-repo', repoKey: '',
    }));
    await app.initSidebarRepos();
    app.nav('dash');
    await wait(30);
    assert.strictEqual(storage.getItem('current_org_id'), 'B', '大厅选B仓应对齐到B组织');
    const picked = app.currentRepo();
    assert.ok(picked && picked.fullName === 'b-org/b-repo', '选仓后 currentRepo 应为B仓');
    assert.strictEqual(picked.orgId, 'B', 'currentRepo 应补齐 orgId');

    // 模拟选仓后刷新：再走一次组织/仓库加载 + nav，不得被A组织默认仓覆盖。
    await app.initSidebarRepos();
    app.nav('dash');
    await wait(30);
    const after = app.currentRepo();
    assert.ok(after && after.fullName === 'b-org/b-repo', '刷新后仍应保持大厅所选B仓');
    assert.strictEqual(storage.getItem('current_org_id'), 'B', '刷新后组织仍为B');
    console.log('  ✅ Test 9: lobby select aligns org before nav and survives refresh');
  }

  // Test 10: 唯一入口收口（源码级）——不再保留 _scopeRepos 副本；大厅选仓等待对齐。
  {
    const appPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
    const APP = fs.readFileSync(appPath, 'utf-8');
    assert.ok(!/function _scopeRepos\(/.test(APP), '不得保留第二份 _scopeRepos 判定');
    assert.ok(APP.indexOf('_scopedRepoList((md && md.repos)') >= 0, 'switchOrg 应走 _scopedRepoList');
    assert.ok(/return _scopedRepoList\(\[r\]\)\.length === 1/.test(APP),
      '单条谓词 _repoInScope 应复用批量唯一入口 _scopedRepoList');
    assert.ok(/var _orgScoped = _scopedRepoList\(managedRepos\)/.test(APP),
      'renderReposFromData 应直接走 _scopedRepoList（无需再判 __orgsList）');
    const reposView = fs.readFileSync(
      path.resolve(__dirname, '../../src/api/frontend/app/src/views/entries/repos-view.js'), 'utf-8');
    const selIdx = reposView.indexOf('window.selectRepo = function');
    const selBody = reposView.slice(selIdx, selIdx + 2200);
    assert.ok(/initSidebarRepos\(\)/.test(selBody) && /\.then\(showDash\)/.test(selBody),
      '大厅 selectRepo 应在 initSidebarRepos 对齐后再 nav');
    assert.ok(/console\.warn\(/.test(selBody) && /\.catch\(/.test(selBody),
      'initSidebarRepos 失败须在 catch 内留痕，不得静默吞没');
    console.log('  ✅ Test 10: single org-scope entry + lobby select waits for alignment');
  }

  console.log('\n✅ All Issue #5483 tests passed!');
  process.exit(0);
}

runTests().catch((e) => {
  console.error('\n❌ Test failed:', e.message);
  console.error(e.stack);
  process.exit(1);
});