/*
 * Issue #6879：工作台跨仓库数据串用回归（需求详情 ↔ 看板 ↔ 需求中心）。
 *
 * 覆盖按仓库收敛的真实行为（lib/repo-scope.js 是唯一入口，视图只调用）：
 *   1. 仓库归属判定区分平台前缀同名仓，容忍大小写与无前缀写法；
 *   2. 列表/看板卡片按当前仓库收敛，别仓（含跨平台同名仓）不得进入；
 *   3. 「仓库全部」只对记录归属的同一仓库生效；
 *   4. 卡片/列表/详情展示带平台标识的仓库名。
 *
 * 运行：node tests/js/test_issue_6879_workbench_cross_repo.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const SCOPE = require(
  path.join(ROOT, 'src/api/frontend/app/src/lib/repo-scope.js'));
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('跨平台同名仓不是同一个仓库', function () {
  assert.strictEqual(SCOPE.sameRepo('gitcode:o/r', 'github:o/r'), false);
  assert.strictEqual(SCOPE.sameRepo('gitcode:o/r', 'gitcode:o/r'), true);
});

check('仓库判定大小写不敏感（大小写差异不得静默丢行）', function () {
  assert.strictEqual(SCOPE.sameRepo('gitcode:SongSpace/Repo', 'gitcode:songspace/repo'), true);
  assert.strictEqual(SCOPE.sameRepo('GitCode:o/r', 'gitcode:O/R'), true);
});

check('缺平台前缀的旧键退回裸名比较', function () {
  assert.strictEqual(SCOPE.sameRepo('o/r', 'gitcode:o/r'), true);
  assert.strictEqual(SCOPE.sameRepo('', 'gitcode:o/r'), false);
});

check('scopeTasks 剔除别仓卡片，保留无仓库键的旧行', function () {
  const rows = [
    { id: 1, repo_key: 'gitcode:a/b' },
    { id: 2, repo_key: 'github:a/b' },
    { id: 3, repo_key: 'gitcode:c/d' },
    { id: 4 },
  ];
  assert.deepStrictEqual(
    SCOPE.scopeTasks(rows, 'gitcode:a/b').map(function (r) { return r.id; }),
    [1, 4]);
  assert.strictEqual(SCOPE.scopeTasks(rows, '').length, rows.length);
});

check('缺省仓库键不判定归属（放行）', function () {
  assert.strictEqual(SCOPE.taskInRepo({ id: 1, repo_key: '' }, 'gitcode:a/b'), true);
  assert.strictEqual(SCOPE.taskInRepo({ id: 1 }, ''), true);
});

check('「仓库全部」只对记录归属的同一仓库生效', function () {
  assert.strictEqual(SCOPE.resolveViewMode('repo_all', 'gitcode:a/b', 'gitcode:a/b'), 'repo_all');
  assert.strictEqual(SCOPE.resolveViewMode('repo_all', 'gitcode:a/b', 'gitcode:c/d'), 'mine');
  assert.strictEqual(SCOPE.resolveViewMode('repo_all', '', 'gitcode:a/b'), 'mine');
  assert.strictEqual(SCOPE.resolveViewMode('repo_all', 'gitcode:a/b', ''), 'repo_all');
  assert.strictEqual(SCOPE.resolveViewMode('mine', 'gitcode:c/d', 'gitcode:a/b'), 'mine');
  assert.strictEqual(SCOPE.resolveViewMode(undefined, '', 'gitcode:a/b'), 'mine');
});

check('仓库名带平台标识，跨平台同名仓可区分', function () {
  const label = function (p) { return p === 'gitcode' ? 'GitCode' : p === 'github' ? 'GitHub' : p; };
  assert.strictEqual(SCOPE.repoLabel('gitcode:o/r', label), 'GitCode · o/r');
  assert.strictEqual(SCOPE.repoLabel('github:o/r', label), 'GitHub · o/r');
  assert.strictEqual(SCOPE.repoLabel('o/r', label), 'o/r');
  assert.strictEqual(SCOPE.repoLabel('', label), '—');
});

check('视图复用唯一收敛入口，不留判仓副本', function () {
  assert.ok(/from '\.\.\/lib\/repo-scope\.js'/.test(VIEW), '视图未引用 repo-scope');
  assert.ok(!/function sameRepo\(/.test(VIEW), '视图自写了 sameRepo');
  assert.ok(!/function taskInRepo\(/.test(VIEW), '视图自写了 taskInRepo');
  assert.ok(!/function scopeTasks\(/.test(VIEW), '视图自写了 scopeTasks');
  // TDZ：setup 期经 currentRepo() 调用壳门户，const 箭头函数会在初始化前抛
  // ReferenceError 使需求中心无法挂载；壳门户必须以提升的函数声明提供。
  assert.ok(/function app\(\)/.test(VIEW), 'app 必须是函数声明（避免 TDZ）');
  assert.ok(/function API\(\)/.test(VIEW), 'API 必须是函数声明（避免 TDZ）');
  assert.ok(!/const app = /.test(VIEW), 'app 不得退回 const 定义');
});

console.log('\n' + passed + ' checks passed');