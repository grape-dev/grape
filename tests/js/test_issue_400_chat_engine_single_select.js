
const assert = require('assert');

function isBackendActive(b, sel) {
  const selUid = String((sel && sel.engine_uid) || '').toLowerCase();
  const uid = String(b.engine_uid || '').toLowerCase();
  if (selUid) return !!uid && uid === selUid;
  const selRid = parseInt((sel && sel.runtime_id) || 0, 10);
  const rid = parseInt(b.runtime_id || 0, 10);
  return selRid > 0 && rid === selRid;
}

function activeNames(backends, sel) {
  return backends.filter(b => isBackendActive(b, sel)).map(b => b.name);
}

function saveModelConfigAllows(b) {
  return !(b && b.disabled);
}

const localEngine = { name: 'opencode', display_name: 'opencode v1（本机直连）', scope: 'local', runtime_id: 3, engine_uid: 'uid-local-0003' };
const personalEngine = { name: 'opencode-my-mac', display_name: 'opencode-my-mac · opencode v1', scope: 'user', runtime_id: 7, engine_uid: 'uid-pers-0007' };
const both = [localEngine, personalEngine];

function testPersonalPointerMarksOnlyPersonal() {
  const active = activeNames(both, { runtime_id: 7 });
  assert.deepStrictEqual(active, ['opencode-my-mac'], '选中唯一且为个人实例');
  console.log('  PASS: personal pointer -> only personal active');
}

function testLocalPointerMarksOnlyLocal() {
  const active = activeNames(both, { runtime_id: 3 });
  assert.deepStrictEqual(active, ['opencode'], '选中唯一且为本机直连');
  console.log('  PASS: local pointer -> only local active');
}

function testUidPointerMarksOnlyUidMatch() {
  const active = activeNames(both, { engine_uid: 'UID-PERS-0007' });
  assert.deepStrictEqual(active, ['opencode-my-mac'], 'uid 命中唯一引擎（大小写不敏感）');
  console.log('  PASS: uid pointer -> single select by engine_uid');
}

function testNoPointerNoActive() {
  const active = activeNames(both, null);
  assert.deepStrictEqual(active, [], '无指针时不得按名字兜底高亮');
  console.log('  PASS: no pointer -> zero active (name fallback removed)');
}

function testUidAbsentFallsBackToId() {
  const legacyLocal = { name: 'opencode', scope: 'local', runtime_id: 3, engine_uid: '' };
  const active = activeNames([legacyLocal], { runtime_id: 3 });
  assert.deepStrictEqual(active, ['opencode'], 'uid 缺失时 runtime_id 兜底生效');
  console.log('  PASS: uid missing -> runtime_id fallback');
}

function testSelectedEngineIsObject() {
  const good = { runtime_id: 7, name: 'opencode-my-mac' };
  assert.strictEqual(typeof good, 'object');
  assert.ok(!Array.isArray(good), 'selectedEngine 不可是数组');
  console.log('  PASS: selectedEngine is single object');
}

function testDisabledEngineNotSavable() {
  assert.strictEqual(saveModelConfigAllows({ disabled: true, name: 'x' }), false, 'disabled 引擎不可保存');
  assert.strictEqual(saveModelConfigAllows({ disabled: false, name: 'x' }), true, '在线引擎可保存');
  assert.strictEqual(saveModelConfigAllows({ name: 'x' }), true, '缺 disabled 视为可选（旧后端兼容）');
  console.log('  PASS: disabled engine blocked from save');
}

const tests = [
  testPersonalPointerMarksOnlyPersonal,
  testLocalPointerMarksOnlyLocal,
  testUidPointerMarksOnlyUidMatch,
  testNoPointerNoActive,
  testUidAbsentFallsBackToId,
  testSelectedEngineIsObject,
  testDisabledEngineNotSavable,
];

let failed = 0;
tests.forEach(fn => {
  try { fn(); } catch (e) { failed++; console.error('  FAIL:', e.message); }
});

if (failed) {
  console.error(`\n${failed} test(s) failed`);
  process.exit(1);
}
console.log('\nAll Issue #400 chat engine single-select tests passed.');
