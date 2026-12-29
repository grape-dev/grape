const assert = require('assert');
const fs = require('fs');
const path = require('path');

const views = path.resolve(__dirname, '../../src/api/frontend/app/src/views');
function read(rel) { return fs.readFileSync(path.join(views, rel), 'utf8'); }

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('目录文案只通过语言包 key，模块内不含中英文文案数组', () => {
  const src = read('permissions/permissionCatalog.js');
  assert.ok(!/label:\s*\[/.test(src), 'label 不应再是双语数组');
  assert.ok(!/desc:\s*\[/.test(src), 'desc 不应再是双语数组');
  assert.ok(/labelKey:\s*'catalog_/.test(src));
  assert.ok(/catalog_level_/.test(src));
  assert.ok(!/catalogDefaultCodes/.test(src), '未使用的 catalogDefaultCodes 应已删除');
});

check('确认弹窗层级由 app.showConfirm 选项提供，业务模块不直接改 overlay', () => {
  const src = read('permissions/useRoleAdmin.js');
  assert.ok(/showConfirm\(message, onConfirm, \{ top: true \}\)/.test(src));
  assert.ok(src.indexOf('grapeConfirmOverlay') < 0);
  assert.ok(!/zIndex/.test(src));
});

check('组织权限页不再保留个人 Key 残留逻辑', () => {
  const src = read('OrganizationPermissions.vue');
  assert.ok(src.indexOf('useKeyAdmin') < 0);
  assert.ok(src.indexOf('/authz/api-tokens') < 0);
  assert.ok(src.indexOf('initPersonalKeys') < 0);
  assert.ok(src.indexOf('keyEditSeq') < 0);
});

check('创建 Key 的范围加载失败不再静默吞掉', () => {
  const src = read('AccountApiKeys.vue');
  assert.ok(!/catch \(e\) \{\}/.test(src), '不应存在空 catch');
  assert.ok(/builder\.partial/.test(src));
});

check('AccountApiKeys 编辑 Key 死流程已移除且等级选项走 CATALOG_LEVELS', () => {
  const src = read('AccountApiKeys.vue');
  assert.ok(src.indexOf('useKeyAdmin') < 0);
  assert.ok(src.indexOf('ensureEditMeta') < 0);
  assert.ok(src.indexOf('openEditKeyState') < 0);
  assert.ok(/CATALOG_LEVELS/.test(src));
  assert.ok(!/"\['rw','ro','none'\]"/.test(src));
  assert.ok(src.indexOf('catalogLevel ===') < 0);
});

check('未使用的死视图 PersonalPermissions 已删除', () => {
  assert.ok(!fs.existsSync(path.join(views, 'PersonalPermissions.vue')));
});

console.log('\n  ' + passed + ' passed');
