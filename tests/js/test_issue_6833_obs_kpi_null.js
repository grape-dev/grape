/*
 * 总览 KPI 的缺失语义：缺失画 `—`，真实 0 画 0
 *
 * 取视图里真实的 kpiVal 与「总览 KPI 格式化」段原文执行，钉死两种取值不会互串：
 * 引擎 0 台是真实结果（`0 / 0`），只有段缺失（null）才是 `—`；token / 可见仓库同理。
 * 用真值判断（`k.engines_total ? … : '—'`）时 0 台会画成 `—`，本用例即红。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/ObservabilityView.vue'),
  'utf8',
);

const KPI_HDR = '// ═══ 总览 KPI 格式化 ═══';
const LIFECYCLE_HDR = '// ═══ 生命周期 ═══';
const OVERVIEW_KPI_HDR = 'const ovKpiQueue = computed(';
const OVERVIEW_KPI_END = '// 图表段 null（后端 degraded）';

function slice(from, to) {
  const i = VIEW.indexOf(from);
  assert.ok(i >= 0, '视图缺少 `' + from + '`');
  const j = VIEW.indexOf(to, i);
  assert.ok(j > i, '视图缺少 `' + to + '`');
  return VIEW.slice(i, j);
}

const kpiValSrc = (function () {
  const i = VIEW.indexOf('function kpiVal(');
  assert.ok(i >= 0, '视图缺少 kpiVal');
  const j = VIEW.indexOf('\n}\n', i);
  assert.ok(j > i, 'kpiVal 未闭合');
  return VIEW.slice(i, j + 3);
})();

const blockSrc = slice(KPI_HDR, LIFECYCLE_HDR);
const overviewKpiSrc = slice(OVERVIEW_KPI_HDR, OVERVIEW_KPI_END);

// computed 只取其值；ovKpis / ovScope 由用例注入
const harness = [
  'const computed = (fn) => ({ get value() { return fn() } });',
  kpiValSrc,
  'const ovKpis = { value: __kpis };',
  'const ovScope = { value: __scope };',
  overviewKpiSrc,
  blockSrc,
  'return {',
  '  engines: ovKpiEngines.value,',
  '  tokens: ovKpiTokens.value,',
  '  repos: ovScopeRepos.value,',
  '};',
].join('\n');

const render = new Function('__kpis', '__scope', harness);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('引擎 0 台画 0/0，不是 —', function () {
  const v = render({ engines_total: 0, engines_online: 0 }, { repos: 0 });
  assert.strictEqual(v.engines, '0 / 0');
});

check('引擎段缺失（null）画 —', function () {
  const v = render({ engines_total: null, engines_online: null }, { repos: 0 });
  assert.strictEqual(v.engines, '—');
});

check('引擎有值时画在线/总数', function () {
  const v = render({ engines_total: 3, engines_online: 2 }, { repos: 0 });
  assert.strictEqual(v.engines, '2 / 3');
});

check('token 缺失画 —，真实 0 画 0，有值千分位', function () {
  assert.strictEqual(render({ tokens: null }, { repos: 0 }).tokens, '—');
  assert.strictEqual(render({ tokens: undefined }, { repos: 0 }).tokens, '—');
  assert.strictEqual(render({ tokens: 0 }, { repos: 0 }).tokens, '0');
  assert.strictEqual(render({ tokens: 1234 }, { repos: 0 }).tokens, (1234).toLocaleString());
});

check('可见仓库 0 画 0，缺失画 —', function () {
  assert.strictEqual(render({}, { repos: 0 }).repos, 0);
  assert.strictEqual(render({}, { repos: null }).repos, '—');
  assert.strictEqual(render({}, null).repos, '—');
});

console.log('\n总览 KPI 缺失语义全部通过 (' + passed + '/5)');