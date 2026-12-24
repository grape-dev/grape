const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const LIB = path.join(ROOT, 'src/api/frontend/app/src/lib/repos-managed.js');
const LIB_SRC = fs.readFileSync(LIB, 'utf8');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const ORDER = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/lib/repo-order.js'), 'utf8');
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');

function check(name, fn) {
  fn();
  console.log('✓ ' + name);
}

async function loadLib() {
  const mod = await import('data:text/javascript;base64,' + Buffer.from(LIB_SRC).toString('base64'));
  return mod.isRepoManaged;
}

(async function main() {
  const isRepoManaged = await loadLib();

  check('in_managed 是权威：true 即已托管（即使 is_hosted=false 的待修复仓）', function () {
    assert.strictEqual(isRepoManaged({ in_managed: true, is_hosted: false }), true);
  });

  check('in_managed=false 即未托管（不被 is_joined 盖过）', function () {
    assert.strictEqual(isRepoManaged({ in_managed: false, is_joined: true }), false);
  });

  check('老接口无 in_managed：is_joined 兜底，再退 is_hosted', function () {
    assert.strictEqual(isRepoManaged({ is_joined: true }), true);
    assert.strictEqual(isRepoManaged({ is_hosted: true }), true);
    assert.strictEqual(isRepoManaged({ is_joined: false, is_hosted: false }), false);
  });

  check('空行/null 一律未托管', function () {
    assert.strictEqual(isRepoManaged(null), false);
    assert.strictEqual(isRepoManaged(undefined), false);
    assert.strictEqual(isRepoManaged({}), false);
  });

  check('三个消费点都引用共享判定，不再各自兜底', function () {
    assert.ok(/export function isRepoManaged/.test(LIB_SRC), 'lib 必须导出判定');
    assert.ok(/in_managed !== undefined/.test(LIB_SRC), '兜底只允许出现在 lib 里');

    assert.ok(/const isManaged = isRepoManaged/.test(VIEW), '卡片直接复用共享判定');
    assert.ok(!/in_managed === undefined/.test(VIEW), '卡片不得再写一份兜底');

    assert.ok(/const ha = isRepoManaged\(a\)/.test(ORDER), '排序必须调用共享判定');
    assert.ok(/const hb = isRepoManaged\(b\)/.test(ORDER), '排序必须调用共享判定');
    assert.ok(!/in_managed === undefined/.test(ORDER), '排序不得再写一份兜底');

    assert.ok(/const managed = isRepoManaged\(row\)/.test(DASH), '工作台必须调用共享判定');
    assert.ok(!/in_managed === undefined/.test(DASH), '工作台不得再写一份兜底');
  });

  console.log('\n#7037 托管判定单一来源：全部通过');
})().catch(function (e) {
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});
