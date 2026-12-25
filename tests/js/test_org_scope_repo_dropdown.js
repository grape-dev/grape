/*
 * 组织上下文与仓库下拉作用域（源码级回归断言）
 *
 * 现场问题（2026-11-19）：
 *   1. 退出登录→重新登录后，顶栏「组织」一直显示 i18n 默认文案「我的组织」——
 *      logout 清掉了 current_org_id，而重新登录后没有任何地方补默认组织，顶栏
 *      的 _updateTbOrgName 直接 return。
 *   2. 切到「个人」组织后，侧栏仓库下拉仍然显示团队组织的仓库（甚至组织仓库
 *      optgroup）——下拉数据源 /repos/managed 在个人组织下会放宽组织过滤，
 *      前端此前照单全收。
 *
 * 约定：
 *   - current_org_id 是唯一组织上下文：已选组织优先，缺失时回落个人组织；
 *     仓库归属只在选仓/深链入口反向对齐组织，不被 _ensureOrgContext 隐式改写；
 *   - 仓库下拉只展示当前组织作用域内的仓库：个人空间不混入团队组织仓库，
 *     团队组织只展示本组织仓库；
 *   - 切仓 / 切组织 / 深链落仓后，顶栏组织名必须同步重绘。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'), 'utf8');
const ORGS = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/Organizations.vue'), 'utf8');

function funcBody(name) {
  const start = APP.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'app.js 缺少 ' + name);
  const rest = APP.slice(start + 1);
  const next = rest.search(/\n  function [A-Za-z_]/);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('登出后重新登录会补默认组织（initSidebarRepos 回填），顶栏只展示已选组织', function () {
  const body = funcBody('_updateTbOrgName');
  assert.ok(/_fetchOrgs\(\)/.test(body), '_updateTbOrgName 应通过 _fetchOrgs 拿组织清单');
  assert.ok(/_validOrgId\(orgs, currentId\)/.test(body),
    '顶栏只展示已选组织；current_org_id 缺失/失效时保留 i18n 默认文案');
  assert.ok(!/_ensureOrgContext\(orgs\)/.test(body),
    '展示层不得隐式改写组织上下文（默认组织回填由 initSidebarRepos 负责）');
  const init = funcBody('initSidebarRepos');
  assert.ok(/_ensureOrgContext\(orgs\)/.test(init),
    '默认组织回填必须由 initSidebarRepos 负责（重新登录后补 current_org_id）');
});

check('已选组织优先，缺失时默认个人组织（不被仓库归属反向改写）', function () {
  const body = funcBody('_ensureOrgContext');
  const iCurrent = body.indexOf('_validOrgId(list, currentId)');
  const iPersonal = body.indexOf('_personalOrgId(list)');
  assert.ok(iCurrent > 0 && iPersonal > iCurrent,
    '应先认 current_org_id，缺失时回落到个人组织');
  assert.ok(body.indexOf('_validOrgId(list, repoOrg)') < 0,
    '仓库 org_id 不得反向改写已选组织（个人空间要能选任意托管仓库）');
  assert.ok(/localStorage\.setItem\('current_org_id', next\)/.test(body),
    '补齐结果应写回 current_org_id');
});

check('仓库下拉按组织作用域过滤', function () {
  // Issue #6376：过滤收口到 _scopeSidebarRepos（按显式组织就绪状态求可见集合），
  // 内部仍复用唯一作用域入口 _scopedRepoList。
  const paint = funcBody('_paintSidebarRepoOptions');
  assert.ok(/_scopeSidebarRepos\(repos, _orgState\)/.test(paint),
    '渲染前应经 _scopeSidebarRepos 按显式组织状态求可见集合');
  const scopeRepos = funcBody('_scopeSidebarRepos');
  assert.ok(/_scopedRepoList\(repos, ctx\)/.test(scopeRepos),
    '组织就绪时 _scopeSidebarRepos 应走唯一作用域入口 _scopedRepoList');
  const scoped = funcBody('_scopedRepoList');
  assert.ok(/_repoInOrgScope\(r, ctx\)/.test(scoped), '_scopedRepoList 应复用 _repoInOrgScope');
  const scope = funcBody('_repoInOrgScope');
  // 个人：只保留个人仓库——组织自动仓库与被团队组织关联的普通仓库都不出现
  assert.ok(/if \(ctx\.isPersonal\) \{[\s\S]*if \(isOrgRepo\) return false;/.test(scope),
    '个人组织：排除组织自动仓库（组织项目）');
  assert.ok(/return !!\(owner && owner\.is_personal\);/.test(scope),
    '个人组织：只保留个人仓库，归属团队组织的仓库不可选（跨组织选仓根因）');
  assert.ok(/return oid === String\(ctx\.id\);/.test(scope),
    '团队组织：只保留该组织仓库');
});

check('切组织时按目标组织挑仓库', function () {
  const body = funcBody('switchOrg');
  assert.ok(!/function _scopeRepos\(list, _orgId, _isPersonal\)/.test(body),
    'switchOrg 不得保留第二份 _scopeRepos 判定（统一走 _scopedRepoList）');
  assert.ok(/_scopedRepoList\(/.test(body), 'switchOrg 应按目标组织经 _scopedRepoList 过滤');
  const team = body.slice(body.indexOf('function _enterTeamOrgWorkbench'));
  assert.ok(/_scopedRepoList\(\(md && md\.repos\) \|\| \[\], _teamCtx\)/.test(team),
    '团队组织只从本组织仓库里找组织仓库');
  const personal = body.slice(body.indexOf('function _loadOrgReposForSwitch'));
  assert.ok(/_switchCtx = \{ id: String\(orgId\), isPersonal: !!_isPersonal \}/.test(personal),
    '个人组织：经作用域过滤只从个人仓库里选，不选团队组织的仓库');
});

check('切仓 / 深链落仓后顶栏组织名同步重绘', function () {
  assert.ok(/localStorage\.setItem\('current_org_id', _repoOrgId\)/.test(funcBody('switchRepo')),
    'switchRepo 应把当前仓库组织写入 current_org_id');
  assert.ok(/_updateTbOrgName\(\)/.test(funcBody('switchRepo')), 'switchRepo 应刷新顶栏组织名');
  const dl = funcBody('_setCurrentRepoFromDeeplink');
  assert.ok(/orgId/.test(dl), '深链落仓应保留 org_id');
  assert.ok(/_updateTbOrgName\(\)/.test(dl) && /initSidebarRepos\(\)/.test(dl),
    '深链落仓后应重绘顶栏与仓库下拉');
});

check('紫色「组织项目」胶囊只在「组织上下文 + 组织仓库」显示', function () {
  const body = funcBody('_updateRepoOrgBadge');
  assert.ok(/badge\.style\.display = \(isTeam && _curIsOrgRepo\) \? 'inline-flex' : 'none'/.test(body),
    '必须同时满足团队组织上下文与 is_org_repo；个人空间/组织关联普通仓库都不显示');
});

check('组织管理返回不会把当前组织反向改写为个人空间', function () {
  const apply = funcBody('_applyRepoState');
  assert.ok(/opts && opts\.keepOrgContext/.test(apply),
    '历史回放应支持保留当前组织上下文');
  assert.ok(/_keepOrg && localStorage\.getItem\('current_org_id'\)/.test(apply),
    '已选组织存在时不得被历史仓库的 orgId 覆盖');
  assert.ok(/window\.addEventListener\('popstate'/.test(APP), '缺少 popstate 监听');
  const pop = APP.slice(APP.indexOf("window.addEventListener('popstate'"));
  assert.ok(/_applyRepoState\(s\.repo, \{ keepOrgContext: true \}\)/.test(pop),
    '浏览器后退恢复仓库时必须保留当前组织');
  const start = ORGS.indexOf('function closeDetail(');
  assert.ok(start >= 0, '缺少 closeDetail');
  const body = ORGS.slice(start, ORGS.indexOf('function closeCreate', start));
  assert.ok(/localStorage\.setItem\('current_org_id', orgId\)/.test(body),
    '返回工作台前应锁定当前管理的组织');
  const open = funcBody('_openOrgManagement');
  assert.ok(/localStorage\.setItem\('current_org_id', id\)/.test(open),
    '点击管理进入详情时就应锁定被管理的组织');
  assert.ok(/nav\('organizations', id\)/.test(open), '锁定后应进入组织详情');
  assert.ok(/app\._openOrgManagement\(/.test(APP), '组织下拉的「管理」入口应复用该函数');
});

console.log('\n组织上下文 / 仓库下拉作用域回归 全部通过 (' + passed + '/7)');
