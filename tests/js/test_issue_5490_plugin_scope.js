/*
 * Issue #5490 — 引擎插件面板「缺件/已装行」作用域行为回归（QA Spec-1 / Spec-2）
 *
 * 直接执行 views/runtime-plugin-scope.js 的纯函数，验用户可见口径：
 *   1) 已装但 disabled（仍在注册表）的期望插件不算缺件，表头/ pill 不报 missing；
 *   2) 已装行只合并与本引擎相关的注册表行（能力链或本引擎 desired 命中），
 *      不能把其它引擎/仓库的全局已装插件铺进本面板并计入 plugin_count；
 *   3) 全局注册表行标 global（启停需二次确认）。
 * 并看护 RuntimesView.vue 委托本模块，避免口径再被抄回页面内。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '../..');
const MODULE = path.join(REPO, 'src/api/frontend/app/src/views/runtime-plugin-scope.js');
const VIEW = path.join(REPO, 'src/api/frontend/app/src/views/RuntimesView.vue');

function loadModule() {
  const src = fs.readFileSync(MODULE, 'utf8').replace(/^export /gm, '');
  return new Function(
    src +
      '\nreturn { computeMissing, computeHealth, mergeInstalledRows };'
  )();
}

const M = loadModule();

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('Spec-1：已装但 disabled 的期望插件不算缺件', function () {
  // 能力链剔除了 disabled（caps 空），但注册表仍有该行（status=disabled）
  const missing = M.computeMissing(
    ['alpha'], ['alpha'], []
  );
  assert.deepStrictEqual(missing, []);
  const health = M.computeHealth(['alpha'], ['alpha'], []);
  assert.strictEqual(health.healthy, true);
  assert.deepStrictEqual(health.missing, []);
});

check('Spec-1：注册表与能力链都没有才算缺件', function () {
  const missing = M.computeMissing(
    ['alpha', 'beta'], ['alpha'], ['gamma']
  );
  assert.deepStrictEqual(missing, ['beta']);
  const health = M.computeHealth(['alpha', 'beta'], ['alpha'], ['gamma']);
  assert.strictEqual(health.healthy, false);
  assert.deepStrictEqual(health.missing, ['beta']);
});

check('Spec-2：其它引擎/仓库的全局已装行不进入本引擎面板', function () {
  const caps = [{ name: 'engine-a', version: '1.0.0', health: 'ok' }];
  const registry = [
    { name: 'engine-a', version: '1.0.0', status: 'installed' },
    { name: 'other-engine-only', version: '9.9.9', status: 'installed' }
  ];
  const rows = M.mergeInstalledRows(caps, registry, ['engine-a']);
  assert.deepStrictEqual(rows.map((r) => r.name).sort(), ['engine-a']);
});

check('Spec-2：disabled 的已装插件经 desired 命中保留（可重新启用）', function () {
  const caps = []; // disabled 被能力链剔除
  const registry = [
    { name: 'disabled-desired', version: '2.0.0', status: 'disabled' },
    { name: 'disabled-other', version: '3.0.0', status: 'disabled' }
  ];
  const rows = M.mergeInstalledRows(caps, registry, ['disabled-desired']);
  assert.deepStrictEqual(rows.map((r) => r.name), ['disabled-desired']);
  assert.strictEqual(rows[0].status, 'disabled');
  assert.strictEqual(rows[0].toggleable, true);
});

check('Spec-2：全局注册表行标 global，能力链独有行不标', function () {
  const caps = [{ name: 'cap-only', version: '1.0.0' }];
  const registry = [{ name: 'cap-only', version: '1.0.0', status: 'installed' }];
  const rows = M.mergeInstalledRows(caps, registry, []);
  const row = rows.find((r) => r.name === 'cap-only');
  assert.strictEqual(row.global, true);
  assert.strictEqual(row.toggleable, true);

  const capsOnly = M.mergeInstalledRows(
    [{ name: 'self-report', version: '1.0.0' }], [], []);
  assert.strictEqual(capsOnly[0].global, false);
  assert.strictEqual(capsOnly[0].toggleable, false);
});

check('Spec-2：注册表行携带三档 scope，仅 org 行需全局确认', function () {
  const registry = [
    { name: 'org-row', version: '1.0.0', status: 'installed', scope: 'org' },
    { name: 'repo-row', version: '1.0.0', status: 'installed', scope: 'repo', owner_id: 'gitcode:o/r' },
    { name: 'user-row', version: '1.0.0', status: 'installed', scope: 'user', owner_id: 'u1' },
  ];
  const rows = M.mergeInstalledRows([], registry, ['org-row', 'repo-row', 'user-row']);
  const byName = {};
  rows.forEach((r) => { byName[r.name] = r; });
  assert.strictEqual(byName['org-row'].global, true);
  assert.strictEqual(byName['repo-row'].global, false);
  assert.strictEqual(byName['repo-row'].scope, 'repo');
  assert.strictEqual(byName['user-row'].global, false);
  assert.strictEqual(byName['user-row'].scope, 'user');

  const view = fs.readFileSync(VIEW, 'utf8');
  const body = view.slice(view.indexOf('function toggleRtPlugin('),
    view.indexOf('function toggleRtPlugin(') + 1200);
  assert.ok(/body\.scope = p\.scope/.test(body),
    '启停必须带 scope，避免改到同名其它归属行');
  assert.ok(/body\.repo = repoKeyValue\(\)/.test(body),
    '仓库档启停必须带 repo');
});

check('看护 RuntimesView.vue 委托 runtime-plugin-scope.js', function () {
  const view = fs.readFileSync(VIEW, 'utf8');
  assert.ok(view.indexOf("from './runtime-plugin-scope.js'") >= 0,
    '必须 import 纯函数模块');
  assert.ok(/computeRtPluginMissing\(/.test(view), '缺件必须走 computeMissing');
  assert.ok(/computeRtPluginHealth\(/.test(view), '健康口径必须走 computeHealth');
  assert.ok(/mergeRtPluginRows\(/.test(view), '已装行合并必须走 mergeInstalledRows');
  assert.ok(view.indexOf('const installedNames = new Set(rtvPluginCapabilityNames') < 0,
    '不得再用「仅能力链」算 missing');
});

console.log('\n#5490 plugin scope 全部通过 (' + passed + '/7)');