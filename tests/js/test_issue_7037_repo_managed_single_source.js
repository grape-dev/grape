/*
 * Issue #7037 CS1-14 — 「是否已托管」只留一处判定
 *
 * 运行：node tests/js/test_issue_7037_repo_managed_single_source.js
 *
 * 锁住的行为：
 *   1. 判定本体在 lib/repos-managed.js：in_managed 为权威；
 *      缺该字段的老接口按 is_joined 兜底，再退 is_hosted；
 *   2. 三个消费点（卡片 ReposView、排序 repo-order、工作台 DashboardView）都调它，
 *      没有各自的兜底拷贝——原先排序只认 is_hosted，卡片认 is_joined || is_hosted，
 *      同一条响应会出现「卡片已托管 / 排序按未托管落位」；
 *   3. 行为用例直接跑函数（结构匹配挡不住逻辑写反）。
 */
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

// ESM 源用 data: 方式加载，避免依赖构建产物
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

    assert.ok(/const isManaged = [^\n]*isRepoManaged\(repo\)/.test(VIEW), '卡片直接复用共享判定');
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
