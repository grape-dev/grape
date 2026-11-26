/*
 * 组织下派 / 仓库地图 UI 源码级回归断言（PR #2337）
 *
 * 覆盖两个现场问题：
 *   1. 关联仓库的子 Issue 不应再显示父组织需求的「任务派发」卡片；
 *   2. 从下派目标跳到子 Issue 时必须保留组织上下文，不能落回个人空间；
 *   3. 任一仓库在排队/分析中时，所有仓库地图「分析」按钮都必须置灰。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ISSUES = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/IssuesView.vue'), 'utf8');
const ORGS = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/Organizations.vue'), 'utf8');

function funcBody(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '缺少函数 ' + name);
  const rest = src.slice(start + 1);
  const next = rest.search(/\n(?:function |watch\(|onMounted|onUnmounted|let |const )/);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('子 Issue（有父标记）不加载父需求的派发详情', function () {
  const body = funcBody(ISSUES, 'loadDispatchDetails');
  assert.ok(/const _ownRaw = String\(\(tk && tk\.issue_number\)/.test(body),
    '下派查询必须使用当前 Issue 自己的编号（不能用父编号）');
  assert.ok(/if \(!tk \|\| tk\.is_pr_event \|\| !orgId \|\| !issueNumber \|\| _parentRaw\)/.test(body),
    '父标记非空时必须提前返回，不发起 dispatch 查询');
  assert.ok(!/_targetRaw/.test(body),
    '不应再把 parent_issue_id 当作 dispatch 查询编号');
});

check('跳转下派目标子 Issue 保留组织上下文并刷新侧栏', function () {
  const body = funcBody(ISSUES, 'openDispatchRepo');
  assert.ok(/localStorage\.setItem\('current_org_id', orgId\)/.test(body),
    '跳转前必须写入 current_org_id');
  assert.ok(/orgId: orgId/.test(body), 'setRepoContext 必须显式带 orgId');
  assert.ok(/G\.app\.initSidebarRepos\(\)/.test(body),
    '跳转后必须刷新侧栏仓库/组织上下文');
  assert.ok(/G\.app\.nav\('tasks', issueNumber\)/.test(body),
    '有子 Issue 时必须进入子 Issue 详情');
  assert.ok(!/\(t && t\.org_id\)/.test(body), 'target payload 不含 org_id，不应保留死分支');
  assert.ok(!/_updateTbOrgName/.test(body),
    'setRepoContext/initSidebarRepos 已刷新顶栏，不应重复调用');
});

check('仓库地图：任一仓库排队/分析中时全局置灰', function () {
  const m = ORGS.match(/const mapRunning = computed\(([\s\S]*?)\n\)\n/);
  assert.ok(m, '缺少 mapRunning computed');
  assert.ok(/repoMap\.value\.some/.test(m[1]), 'mapRunning 必须检查所有仓库');
  assert.ok(/repoMapStatus\(x\)/.test(m[1]), 'mapRunning 必须复用统一状态映射');
  assert.ok(/queued/.test(m[1]) && /analyzing/.test(m[1]),
    'queued / analyzing 都必须计入 running');
  assert.ok((ORGS.match(/:disabled="mapRunning"/g) || []).length >= 2,
    '批量与单仓两个分析按钮都必须绑定 mapRunning');
  assert.ok(/mapRunning\.value/.test(funcBody(ORGS, 'analyzeAllMap')),
    'analyzeAllMap 必须拦截 running 状态');
  assert.ok(/mapRunning\.value/.test(funcBody(ORGS, 'analyzeOneMap')),
    'analyzeOneMap 必须拦截 running 状态');
  assert.ok(/repoMapStatus\(x\)/.test(funcBody(ORGS, '_startMapPoll')),
    '轮询必须使用 ai_status 映射，不能用原始 status');
  const status = funcBody(ORGS, 'repoMapStatus');
  assert.ok(/queued: 'queued'/.test(status) && /running: 'analyzing'/.test(status),
    'repoMapStatus 必须把 ai_status 映射为 queued/analyzing');
});

console.log('\n' + passed + ' checks passed');
