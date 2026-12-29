const assert = require('assert');
const path = require('path');
const fs = require('fs');

const ORG_P = { id: 'P', name: '个人空间', is_personal: true, role: 'member', org_mode: 'personal', upgrade_required: false };
const ORG_FULL = { id: 'F', name: '完整组织', is_personal: false, role: 'member', org_mode: 'full', upgrade_required: false };
const ORG_SINGLE = { id: 'S', name: '单仓组织', is_personal: false, role: 'member', org_mode: 'legacy', upgrade_required: true };
const ORG_MULTI = { id: 'M', name: '多仓组织', is_personal: false, role: 'owner', org_mode: 'legacy', upgrade_required: true };
const ORG_MULTI_MEMBER = { id: 'MM', name: '多仓成员组织', is_personal: false, role: 'member', org_mode: 'legacy', upgrade_required: true };
const ORG_EMPTY = { id: 'E', name: '空组织', is_personal: false, role: 'member', org_mode: 'legacy', upgrade_required: true };

const REPOS = [
  { full_name: 'f-org/f-org-repo', repo_owner: 'f-org', repo_name: 'f-org-repo', repo_key: '', org_id: 'F', is_org_repo: true },
  { full_name: 's-org/s-linked', repo_owner: 's-org', repo_name: 's-linked', repo_key: '', org_id: 'S', is_org_repo: false },
  { full_name: 'm-org/m-repo1', repo_owner: 'm-org', repo_name: 'm-repo1', repo_key: '', org_id: 'M', is_org_repo: false },
  { full_name: 'm-org/m-repo2', repo_owner: 'm-org', repo_name: 'm-repo2', repo_key: '', org_id: 'M', is_org_repo: false },
  { full_name: 'mm-org/mm-repo1', repo_owner: 'mm-org', repo_name: 'mm-repo1', repo_key: '', org_id: 'MM', is_org_repo: false },
  { full_name: 'mm-org/mm-repo2', repo_owner: 'mm-org', repo_name: 'mm-repo2', repo_key: '', org_id: 'MM', is_org_repo: false },
  { full_name: 'b-org/b-repo', repo_owner: 'b-org', repo_name: 'b-repo', repo_key: '', org_id: 'B', is_org_repo: true, is_org_repo_other: true },
];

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
    'nav-dash', 'nav-scene-market', 'repoPickerIcon',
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

function makeApi() {
  const calls = [];
  return {
    calls,
    get(url) {
      calls.push(url);
      if (url === '/orgs') return Promise.resolve([ORG_P, ORG_FULL, ORG_SINGLE, ORG_MULTI, ORG_MULTI_MEMBER, ORG_EMPTY]);
      if (url === '/repos/member') return Promise.resolve({ repos: REPOS });
      if (url === '/repos/managed') return Promise.resolve({ repos: REPOS });
      if (url === '/auth/profile') return Promise.resolve({ nickname: 'Test', username: 'test', managed_repos: [] });
      if (url.indexOf('/dashboard/') === 0) return Promise.resolve({ _scenes: [], role: 'Member' });
      if (url.indexOf('/scenes/with-pipeline') === 0) return Promise.resolve({ scenes: [], total: 0 });
      return Promise.resolve({});
    },
    put: () => Promise.resolve({}),
    del: () => Promise.resolve({}),
    post(url) { calls.push('POST ' + url); return Promise.resolve({ provision_status: 'provisioning' }); },
    scheduleProactiveRefresh: () => {},
  };
}

function loadApp() {
  const { dom, elements } = makeDom();
  elements.repoSelect.querySelectorAll = () => [{}, {}];
  const storage = makeStorage();
  const session = makeStorage();
  const api = makeApi();
  const location = { hash: '', href: '', search: '', pathname: '/' };
  global.document = dom;
  global.fmtLocalTime = (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '-');
  global.fmtTimestamp8 = (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '-');
  global.localStorage = storage;
  global.sessionStorage = session;
  global.API = api;
  global.I18N = {
    t: (k, vars) => {
      const table = {
        'app.repo.select': '选择仓库...',
        'app.repo.org_scope_empty': '该组织暂无仓库',
        'app.repo.org_empty_hint': '当前组织下没有可用的仓库，请切换组织或前往仓库大厅选择其它组织的仓库',
        'app.repo.back_to_select': '返回仓库选择',
        'app.repo.pick_first': '请先在仓库下拉里选择一个仓库',
        'app.repo.add_new': '新增仓库托管',
        'app.repo.no_match': '无匹配仓库',
        'organizations.switch_org.no_repos': '该组织下暂无托管仓库',
        'organizations.switch_org.success': '已切换组织',
        'organizations.switch_org.already_current': '已在当前空间',
        'organizations.switch_org.current': '当前已是该组织',
        'organizations.switch_org.org_repo_missing_title': '该组织尚未创建组织仓库，已有 {n} 个关联仓库',
        'organizations.switch_org.org_repo_missing_hint': '请选择一个关联仓库进入工作台',
        'organizations.detail.upgrade_title': '升级为完整组织',
        'organizations.detail.upgrade_hint': '该组织创建于组织仓库能力上线前，尚未绑定组织仓库。',
        'organizations.detail.upgrade_button': '一键升级',
        'organizations.detail.upgrade_started': '已开始升级，正在补齐组织仓库与 Loop…',
        'organizations.detail.upgrade_failed_fallback': '升级失败，请稍后重试',
        'organizations.detail.upgrade_admin_hint': '仅组织 owner/admin 可执行一键升级',
        'organizations.detail.repo_linked': '关联仓库',
        'organizations.my_orgs': '我的组织',
        'app.current_project': '当前项目',
        'common.loading': '加载中...',
        'common.load_failed': '加载失败',
      };
      let s = table[k] || k;
      if (vars) {
        s = s.replace(/\{\{?(\w+)\}?\}/g, (m, name) => (Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : m));
      }
      return s;
    },
    getLang: () => 'zh',
  };
  global.window = {
    _currentView: '',
    __orgsList: [ORG_P, ORG_FULL, ORG_SINGLE, ORG_MULTI, ORG_MULTI_MEMBER, ORG_EMPTY],
    _orgMetaById: {},
    location,
    history: {
      pushState: (s, t, u) => {
        if (typeof u === 'string' && u.charAt(0) === '/') {
          const i = u.indexOf('#');
          location.pathname = i >= 0 ? u.slice(0, i) : u;
          location.hash = i >= 0 ? u.slice(i) : '';
        }
      },
      replaceState: (s, t, u) => {
        if (typeof u === 'string' && u.charAt(0) === '/') {
          const i = u.indexOf('#');
          location.pathname = i >= 0 ? u.slice(0, i) : u;
          location.hash = i >= 0 ? u.slice(i) : '';
        }
      },
      state: null,
    },
    GrapeDeepLink: require('../../src/api/frontend/shell/js/deeplink.js'),
    addEventListener: () => {},
    dispatchEvent: () => {},
    innerWidth: 1024,
    innerHeight: 768,
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
  };
  global.window.__orgsList.forEach((o) => { global.window._orgMetaById[String(o.id)] = o; });
  global.requestAnimationFrame = (fn) => setTimeout(fn, 0);
  global.AbortController = function () { this.signal = {}; this.abort = () => {}; };
  global.URLSearchParams = URLSearchParams;
  global.$ = (id) => dom.getElementById(id);
  global.renderDashboard = () => {};
  global.window.renderDashboard = global.renderDashboard;
  const appPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
  const code = fs.readFileSync(appPath, 'utf-8');
  const fn = new Function(code + '\nreturn typeof app !== "undefined" ? app : null;');
  const app = fn();
  return { app, elements, storage, session, api, location };
}

function wait(ms) { return new Promise((r) => setTimeout(r, ms || 40)); }

async function runTests() {
  console.log('Running Issue #8038 tests...\n');

  {
    const { app, session, storage, elements } = loadApp();
    storage.setItem('current_org_id', 'P');
    global.window._currentView = 'dash';
    app.switchOrg('F');
    await wait(120);
    const cur = app.currentRepo();
    assert.ok(cur && cur.fullName === 'f-org/f-org-repo', 'full 组织应进入组织仓库');
    assert.strictEqual(cur.isOrgRepo, true, '组织仓库 isOrgRepo=true');
    assert.strictEqual(cur.orgId, 'F', '组织仓库归属目标组织');
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织下暂无托管仓库') < 0, 'full 组织不得落空态');
    console.log('  ✓ full 组织保持进入组织仓库');
  }

  {
    const { app, session, storage, location } = loadApp();
    storage.setItem('current_org_id', 'P');
    global.window._currentView = 'dash';
    app.switchOrg('S');
    await wait(120);
    const cur = app.currentRepo();
    assert.ok(cur && cur.fullName === 's-org/s-linked', '单关联仓应直接进入该关联仓库');
    assert.strictEqual(cur.isOrgRepo, false, '关联仓库 isOrgRepo=false');
    assert.strictEqual(cur.orgId, 'S', '关联仓库归属目标组织');
    assert.strictEqual(storage.getItem('current_org_id'), 'S', '当前组织仍为目标组织');
    assert.strictEqual(location.pathname, '/app/s-org/s-linked/', 'URL 指向该关联仓库');

    const persisted = JSON.parse(session.getItem('currentRepo'));
    assert.strictEqual(persisted.orgId, 'S', '刷新保持 currentRepo.orgId 指向目标组织');
    assert.strictEqual(persisted.isOrgRepo, false, '刷新保持 isOrgRepo=false');
    app.nav('dash');
    await wait(60);
    assert.strictEqual(app.currentRepo().orgId, 'S', '刷新/导航后仍指向目标组织');
    console.log('  ✓ 单关联仓直接进入且组织上下文保持');
  }

  {
    const { app, session, storage, elements } = loadApp();
    storage.setItem('current_org_id', 'P');
    global.window.__repoPlatformLinks = { has_any: true };
    global.window.location.hash = '#dash';
    global.window._currentView = 'dash';
    app.switchOrg('M');
    await wait(120);
    assert.strictEqual(app.currentRepo(), null, '多关联仓不得自动选中首个');
    assert.strictEqual(session.getItem('currentRepo'), null, '多关联仓清空当前仓库');
    const html = elements.pageContent.innerHTML;
    assert.ok(html.indexOf('该组织尚未创建组织仓库，已有 2 个关联仓库') >= 0, '展示准确原因与关联仓库数量');
    assert.ok(html.indexOf('m-org/m-repo1') >= 0 && html.indexOf('m-org/m-repo2') >= 0, '展示关联仓库入口');
    assert.ok(html.indexOf('升级为完整组织') >= 0, 'owner 看到升级提示');
    assert.ok(html.indexOf('一键升级') >= 0, 'owner 看到一键升级按钮');

    app.nav('dash');
    await wait(120);
    assert.strictEqual(app.currentRepo(), null, '刷新多关联仓组织仍不自动选中首个');
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织尚未创建组织仓库，已有 2 个关联仓库') >= 0,
      '刷新后仍展示多关联仓选择卡');

    app._enterOrgLinkedRepo('M', 'm-org/m-repo2');
    await wait(120);
    const cur = app.currentRepo();
    assert.ok(cur && cur.fullName === 'm-org/m-repo2', '手动选择后进入所选关联仓库');
    assert.strictEqual(cur.isOrgRepo, false, '手动选择关联仓库 isOrgRepo=false');
    assert.strictEqual(cur.orgId, 'M', '手动选择后 orgId 仍指向目标组织');
    assert.strictEqual(storage.getItem('current_org_id'), 'M', '手动选择后当前组织为目标组织');
    console.log('  ✓ 多关联仓不自动选择并可手动进入且owner显示升级');
  }

  {
    const { app, storage, elements } = loadApp();
    storage.setItem('current_org_id', 'P');
    global.window._currentView = 'dash';
    app.switchOrg('MM');
    await wait(120);
    assert.strictEqual(app.currentRepo(), null, '普通成员多关联仓不得自动选中');
    const html = elements.pageContent.innerHTML;
    assert.ok(html.indexOf('该组织尚未创建组织仓库，已有 2 个关联仓库') >= 0, '成员看到准确原因');
    assert.ok(html.indexOf('升级为完整组织') < 0, '普通成员不显示升级标题');
    assert.ok(html.indexOf('一键升级') < 0, '普通成员不显示一键升级按钮');
    assert.ok(html.indexOf('mm-org/mm-repo1') >= 0, '成员仍可看到关联仓库入口');
    console.log('  ✓ 普通成员不显示升级提示');
  }

  {
    const { app, session, storage, elements } = loadApp();
    storage.setItem('current_org_id', 'F');
    session.setItem('currentRepo', JSON.stringify({ fullName: 'f-org/f-org-repo', owner: 'f-org', name: 'f-org-repo', isOrgRepo: true, orgId: 'F' }));
    global.window.__repoPlatformLinks = { has_any: true };
    global.window._currentView = '';
    const appPath = path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js');
    const src = fs.readFileSync(appPath, 'utf8');
    assert.ok(/_scopedRepoList\(\(md && md\.repos\) \|\| \[\], _teamCtx\)/.test(src), '团队切换仍走唯一作用域入口');
    assert.ok(src.indexOf("_orgMetaFor(orgId)") >= 0, '消费 /orgs 下发的组织元信息');
    assert.ok(/meta\.org_mode === 'legacy' \|\| meta\.upgrade_required/.test(src), 'legacy 判定消费后端 org_mode/upgrade_required');
    app.switchOrg('E');
    await wait(120);
    assert.strictEqual(app.currentRepo(), null, '真正 0 仓库组织清空 currentRepo');
    assert.ok(elements.pageContent.innerHTML.indexOf('该组织暂无仓库') >= 0, '真正 0 仓库组织保留现有空态');
    assert.ok(elements.pageContent.innerHTML.indexOf('尚未创建组织仓库') < 0, '真正 0 仓库不显示缺组织仓库文案');
    console.log('  ✓ 真正 0 仓库组织保留现有空态');
  }

  {
    const zh = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/zh/organizations.json'), 'utf8'));
    const en = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/en/organizations.json'), 'utf8'));
    assert.ok(zh.switch_org.org_repo_missing_title && zh.switch_org.org_repo_missing_hint, '中文文案齐全');
    assert.ok(en.switch_org.org_repo_missing_title && en.switch_org.org_repo_missing_hint, '英文文案齐全');
    assert.ok(zh.switch_org.org_repo_missing_title.indexOf('{n}') >= 0 && en.switch_org.org_repo_missing_title.indexOf('{n}') >= 0, '文案包含数量占位');
    assert.ok(zh.switch_org.org_repo_missing_title.indexOf('尚未创建组织仓库') >= 0, '文案不再说成没有仓库');
    console.log('  ✓ zh/en 文案齐全且语义准确');
  }

  console.log('\n✅ All Issue #8038 tests passed!');
  process.exit(0);
}

runTests().catch((e) => {
  console.error('\n❌ Test failed:', e.message);
  console.error(e.stack);
  process.exit(1);
});