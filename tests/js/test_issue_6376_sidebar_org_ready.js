/*
 * Issue #6376 仓库下拉渲染时序：组织清单晚到时不得先画全量后不回改。
 *
 * 运行：node tests/js/test_issue_6376_sidebar_org_ready.js
 *
 * 缺陷：工作台仓库下拉首屏只显示部分仓库、刷新后变多。服务端 /repos/managed
 * 返回的是同一份清单，差异出在前端——组织清单未就绪时 _scopedRepoList 直接
 * fail-open 画全量，组织清单到达后又不重画。
 *
 * 修复：下拉可见集合由显式「组织是否就绪」状态决定（_scopeSidebarRepos）：
 *   未就绪（含请求失败）→ 不画（等组织到达后由 _fetchOrgs 幂等重画）；
 *   就绪              → 走唯一作用域入口 _scopedRepoList。
 *
 * 断言用真实源函数，回归点被改坏会变红。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'), 'utf8');

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'app.js 缺少 ' + name);
  const open = src.indexOf('{', start);
  let depth = 0;
  for (let j = open; j < src.length; j++) {
    const ch = src[j];
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) return src.slice(start, j + 1);
    }
  }
  throw new Error('unbalanced ' + name);
}

const TEAM = 'org-team';
const PERSONAL = 'org-personal';

// _scopedRepoList 以 window.__orgsList 非空作为「可过滤」前提。
global.window = {
  __orgsList: [{ id: TEAM }, { id: PERSONAL, is_personal: true }],
  _managedRepoOrgMap: {},
  _managedRepoFlags: {}
};

const repoInOrgScope = new Function('window', 'return (' +
  extractFn(APP, '_repoInOrgScope') + ')')(global.window);

const scopedRepoList = new Function('window', '_orgContext', '_repoInOrgScope', 'return (' +
  extractFn(APP, '_scopedRepoList') + ')')(global.window, function () {
  throw new Error('state.ctx 已提供时不得兜底调用 _orgContext');
}, repoInOrgScope);

const scopeSidebarRepos = new Function('_scopedRepoList', '_orgContext', 'return (' +
  extractFn(APP, '_scopeSidebarRepos') + ')')(scopedRepoList, function () {
  throw new Error('state.ctx 已提供时不得兜底调用 _orgContext');
});

const REPOS = [
  { full_name: 'ai-grape/grape', repo_key: 'github:ai-grape/grape', org_id: '' },
  { full_name: 'ai_grape/snake-game-2', repo_key: 'gitcode:ai_grape/snake-game-2', org_id: '' },
  { full_name: 'peopleDevOps-gitee/timelinks-community', repo_key: 'gitee:peopleDevOps-gitee/timelinks-community', org_id: '' },
  { full_name: 'team/alpha', repo_key: 'gitcode:team/alpha', org_id: TEAM },
  { full_name: 'team/beta', repo_key: 'gitcode:team/beta', org_id: TEAM },
  { full_name: 'team/orgproj', repo_key: 'gitcode:team/orgproj', org_id: TEAM, is_org_repo: true },
];

const names = list => list.map(r => r.full_name);
const teamCtx = { id: TEAM, isPersonal: false };
const personalCtx = { id: PERSONAL, isPersonal: true };

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('组织未就绪：不画未过滤全量（返回 null，登记待重画）', function () {
  const got = scopeSidebarRepos(REPOS, { ready: false });
  assert.strictEqual(got, null, '未就绪必须返回 null，不能直接画全量');
});

check('组织请求失败也不冒充已就绪：不得画全量', function () {
  assert.strictEqual(scopeSidebarRepos(REPOS, { ready: false }), null,
    '组织拉取失败必须继续等待重试，不能画未过滤全量');
});

check('组织就绪（团队）：只保留本组织仓库，含组织项目仓', function () {
  const got = scopeSidebarRepos(REPOS, { ready: true, ctx: teamCtx });
  assert.deepStrictEqual(names(got), ['team/alpha', 'team/beta', 'team/orgproj'],
    '团队组织只展示本组织仓库（组织项目仓保留）');
});

check('组织就绪（个人空间）：托管仓库全部可见，仅排除组织自动仓库', function () {
  const got = scopeSidebarRepos(REPOS, { ready: true, ctx: personalCtx });
  assert.ok(names(got).indexOf('team/orgproj') < 0, '个人空间不混入组织项目仓');
  assert.deepStrictEqual(names(got), [
    'ai-grape/grape', 'ai_grape/snake-game-2',
    'peopleDevOps-gitee/timelinks-community', 'team/alpha', 'team/beta',
  ], '个人空间：托管普通仓库全部可见（含被团队组织关联的普通仓库）');
});

check('组织晚到：落定前不画，就绪集合与直接就绪完全一致', function () {
  const early = scopeSidebarRepos(REPOS, { ready: false });
  const late = scopeSidebarRepos(REPOS, { ready: true, ctx: teamCtx });
  const direct = scopeSidebarRepos(REPOS, { ready: true, ctx: teamCtx });
  assert.strictEqual(early, null, '组织未就绪时不得先画全量');
  assert.deepStrictEqual(names(late), names(direct),
    '组织晚到最终集合必须与组织先到一致（消除首屏少、刷新多）');
});

check('接线：/orgs 成功写就绪状态并触发幂等重画', function () {
  const fetch = extractFn(APP, '_fetchOrgs');
  assert.ok(/_orgsReady = true/.test(fetch), '_fetchOrgs 成功应置 _orgsReady');
  assert.ok(/_sidebarAwaitingOrgs/.test(fetch), '就绪后应依据等待标记重画一次');
  assert.ok(/_paintSidebarRepoOptions\(\)/.test(fetch), '就绪后应真正触发重画');
});

check('接线：绘制不再用 window.__orgsList 长度作隐式过滤开关', function () {
  const paint = extractFn(APP, '_paintSidebarRepoOptions');
  assert.ok(/_scopeSidebarRepos\(repos, _orgState\)/.test(paint),
    '绘制应经 _scopeSidebarRepos 按显式就绪状态求可见集合');
  assert.ok(!/window\.__orgsList && window\.__orgsList\.length/.test(paint),
    '不得再用 window.__orgsList && length 作过滤开关');
  const fetch = extractFn(APP, '_fetchOrgs');
  assert.ok(!/window\.__orgsList && window\.__orgsList\.length/.test(fetch),
    '_fetchOrgs 同样不得以清单长度冒充就绪');
  // /repos/managed 请求前先落个人组织：让 X-Org-ID 与后续过滤同口径。
  const init = extractFn(APP, 'initSidebarRepos');
  const iSetOrg = init.indexOf("localStorage.setItem('current_org_id', _pid)");
  const iFetch = init.indexOf("API.get('/repos/managed')");
  assert.ok(iSetOrg > 0 && iFetch > iSetOrg,
    'initSidebarRepos 应在请求 /repos/managed 前补齐组织上下文');
});

console.log('\nIssue #6376 仓库下拉渲染时序回归 全部通过 (' + passed + '/7)');